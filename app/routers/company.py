import asyncio
import json
import logging
import re
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException
from pydantic import AnyHttpUrl, BaseModel

import app.crud.company as crud_company
from app.ai.openai import get_async_openai_client
from app.ai.recommend import get_recommendation
from app.ai.scraper import scrape_company_website
from app.config.postgres import get_session
from app.crud.publication_mapper import convert_company_to_schema
from app.models.publication_models import CompanyPublicationMatch, Publication
from app.schemas.company_schemas import (
    CompanyPublicationMatchSchema,
    CompanySchema,
    CompanyUpdateSchema,
)
from app.util.clerk import AuthUser, get_auth_user
from app.util.messages_helper import (
    send_recommendation_notification,
    send_welcome_notification_with_summary,
)
from app.util.publication_utils.publication_converter import PublicationConverter


companies_router = APIRouter()

# Strong references to fire-and-forget background tasks; see create_company.
_background_tasks: set[asyncio.Task] = set()


class WebsiteScrapingRequest(BaseModel):
    website_url: AnyHttpUrl


@companies_router.get("/company/", response_model=CompanySchema)
async def get_current_company(
    auth_user: AuthUser = Depends(get_auth_user),
) -> CompanySchema:
    """Get the company for the authenticated user by email."""
    if not auth_user.email:
        raise HTTPException(status_code=400, detail="User email not available")

    with get_session() as session:
        company = crud_company.get_company_by_email(
            email=auth_user.email, session=session
        )
        if not company:
            raise HTTPException(status_code=404, detail="Company not found")

        return await convert_company_to_schema(company)


@companies_router.get("/company/{vat_number}", response_model=CompanySchema)
async def get_company_by_vat_number(
    vat_number: str, auth_user: AuthUser = Depends(get_auth_user)
) -> CompanySchema:
    """Get a company by its VAT number. User must be authenticated."""
    if not auth_user.email:
        raise HTTPException(status_code=400, detail="User email not available")

    with get_session() as session:
        # Check if the user has access to this company (admin check or same company)
        user_company = crud_company.get_company_by_email(
            email=auth_user.email, session=session
        )
        if not user_company or user_company.vat_number != vat_number:
            raise HTTPException(
                status_code=403, detail="Not authorized to access this company"
            )

        company = crud_company.get_company_by_vat_number(
            vat_number=vat_number, session=session
        )
        if not company:
            raise HTTPException(status_code=404, detail="Company not found")

        return await convert_company_to_schema(company)


@companies_router.post("/company/", response_model=CompanySchema)
async def create_company(
    company: CompanySchema,
    auth_user: AuthUser = Depends(get_auth_user),
) -> CompanySchema:
    """Create a new company. User must be authenticated."""
    if not auth_user.email:
        raise HTTPException(status_code=400, detail="User email not available")

    # Ensure the company email includes the authenticated user's email
    if auth_user.email not in company.emails:
        company.emails.append(auth_user.email)

    with get_session() as session:
        # Check if the user already has a company
        existing_company = crud_company.get_company_by_email(
            email=auth_user.email, session=session
        )
        if existing_company:
            raise HTTPException(status_code=400, detail="User already has a company")

        created_company = crud_company.create_company(
            company_schema=company, session=session
        )
        if not created_company:
            raise HTTPException(status_code=500, detail="Failed to create company")

        # Held in a module-level set until it finishes. asyncio keeps only a
        # weak reference to a running task, so a fire-and-forget create_task can
        # be garbage-collected mid-flight -- here that would mean a brand new
        # company silently never gets its recommendations.
        task = asyncio.create_task(
            generate_recommendations_for_new_company(
                company_vat_number=created_company.vat_number
            )
        )
        _background_tasks.add(task)
        task.add_done_callback(_background_tasks.discard)

        from app.routers.stripe import attach_pending_managed_plan

        await asyncio.to_thread(
            attach_pending_managed_plan, auth_user.user_id, created_company.vat_number
        )

        return await convert_company_to_schema(created_company)


@companies_router.patch("/company/", response_model=CompanySchema)
async def update_current_company(
    company_update: CompanyUpdateSchema, auth_user: AuthUser = Depends(get_auth_user)
) -> CompanySchema:
    """Update the authenticated user's company with partial data."""
    if not auth_user.email:
        raise HTTPException(status_code=400, detail="User email not available")

    with get_session() as session:
        # Get the user's company to verify ownership
        existing_company = crud_company.get_company_by_email(
            email=auth_user.email, session=session
        )
        if not existing_company:
            raise HTTPException(status_code=404, detail="Company not found")

        # Get only the fields that were actually provided in the update request
        update_data = company_update.model_dump(exclude_unset=True, exclude_none=True)

        # Add the VAT number for the database query
        update_data["vat_number"] = existing_company.vat_number

        # Ensure the authenticated user's email stays in the emails list if emails are being updated
        if "emails" in update_data and auth_user.email not in update_data["emails"]:
            update_data["emails"].append(auth_user.email)

        # Update in database with only the changed fields
        updated_company = crud_company.update_company(
            company_schema=update_data, session=session
        )

        if not updated_company:
            raise HTTPException(status_code=500, detail="Failed to update company")

        return await convert_company_to_schema(updated_company)


@companies_router.post("/company/scrape-website", response_model=dict)
async def scrape_company_website_endpoint(
    request: WebsiteScrapingRequest,
    auth_user: AuthUser = Depends(get_auth_user),
) -> dict:
    """
    Scrape a company website to automatically extract company information.
    This can be used during onboarding to pre-fill company details.
    """
    if not auth_user.email:
        raise HTTPException(status_code=400, detail="User email not available")

    # Get the OpenAI client
    client = get_async_openai_client()

    # Scrape the website
    try:
        scraped_data_str = await scrape_company_website(
            website_url=str(request.website_url), client=client
        )

        if not scraped_data_str:
            raise HTTPException(
                status_code=422,
                detail="Could not extract information from the provided website",
            )

        # Parse the JSON response
        try:
            scraped_data = json.loads(scraped_data_str)
        except json.JSONDecodeError:
            logging.error(f"Invalid JSON response: {scraped_data_str}")
            raise HTTPException(
                status_code=500, detail="Error processing website information"
            )

        # Process sectors to match our schema format
        processed_sectors = []
        if scraped_data.get("sectors"):
            for sector_data in scraped_data["sectors"]:
                if sector_data.get("sector") and sector_data.get("confidence", 0) > 0.5:
                    processed_sectors.append(
                        {
                            "sector": sector_data["sector"],
                            "cpv_codes": sector_data["cpv_codes"],
                        }
                    )

        # Construct response with fields suitable for onboarding
        response = {
            "vat_number": re.sub(
                r"[^a-zA-Z0-9]", "", scraped_data.get("vat_number") or ""
            ),
            "name": scraped_data.get("company_name"),
            "summary_activities": scraped_data.get("summary_activities"),
            "interested_sectors": processed_sectors,
            "employee_count": scraped_data.get("employee_count"),
            "operating_regions": scraped_data.get("operating_regions", []),
            "activity_keywords": scraped_data.get("activity_keywords", []),
        }

        return response

    except Exception as e:
        logging.error(f"Error in website scraping: {str(e)}")
        raise HTTPException(
            status_code=500, detail="Could not process that website."
        )


def get_three_workdays_back():
    """
    Get a date that is 3 workdays back from today.
    If today is a weekend, start from the previous Friday.
    """
    today = datetime.now()

    # If today is weekend (Saturday=5, Sunday=6), go back to Friday
    if today.weekday() >= 5:  # Weekend
        # Go back to the previous Friday
        days_back_to_friday = today.weekday() - 4  # Friday is weekday 4
        start_date = today - timedelta(days=days_back_to_friday)
    else:
        start_date = today

    # Now go back 3 workdays from the start_date
    workdays_back = 0
    current_date = start_date

    while workdays_back < 3:
        current_date = current_date - timedelta(days=1)
        # If it's a workday (Monday=0 to Friday=4)
        if current_date.weekday() < 5:
            workdays_back += 1

    return current_date


async def generate_recommendations_for_new_company(company_vat_number: str):
    """
    Enhanced background task to generate recommendations for a newly created company
    for all active publications from the past 2 weeks.
    """
    logging.info(
        f"Starting background recommendation generation for company {company_vat_number} (going back 2 weeks)"
    )

    try:
        # Go back 2 weeks instead of 1 week
        three_days_back = get_three_workdays_back()

        with get_session() as session:
            company = await asyncio.to_thread(
                crud_company.get_company_by_vat_number,
                vat_number=company_vat_number,
                session=session,
            )

            if not company:
                logging.error(
                    f"Company {company_vat_number} not found for recommendation generation"
                )
                return

            # Get active publications from the past 2 weeks
            publications = await asyncio.to_thread(
                lambda: session.query(Publication)
                .filter(
                    Publication.publication_date >= three_days_back,
                    Publication.vault_submission_deadline > datetime.now(),
                )
                .all()
            )

            logging.info(
                f"Found {len(publications)} publications from the past 2 weeks for recommendation analysis"
            )

            match_count = 0
            notification_count = 0

            # Process each publication for recommendations
            for publication in publications:
                try:
                    # Check if we already have a match for this publication
                    existing_match = await asyncio.to_thread(
                        lambda: session.query(CompanyPublicationMatch)
                        .filter(
                            CompanyPublicationMatch.company_vat_number
                            == company.vat_number,
                            CompanyPublicationMatch.publication_workspace_id
                            == publication.publication_workspace_id,
                        )
                        .first()
                    )

                    if existing_match:
                        # Skip if we already have a match for this publication
                        continue

                    # Generate recommendation using the AI system
                    match, match_percentage = await asyncio.to_thread(
                        get_recommendation,
                        publication=publication,
                        company=company,
                    )

                    if (
                        match and match_percentage > 0.5
                    ):  # Lower threshold for new companies to get more initial recommendations
                        # Create match record
                        match_schema = CompanyPublicationMatchSchema(
                            company_vat_number=company.vat_number,
                            publication_workspace_id=publication.publication_workspace_id,
                            match_percentage=float(match_percentage),
                            is_recommended=True,
                            is_saved=False,
                            is_viewed=False,
                        )

                        # Add to database
                        company_match = CompanyPublicationMatch(
                            company_vat_number=match_schema.company_vat_number,
                            publication_workspace_id=match_schema.publication_workspace_id,
                            match_percentage=match_schema.match_percentage,
                            is_recommended=match_schema.is_recommended,
                            is_saved=match_schema.is_saved,
                            is_viewed=match_schema.is_viewed,
                        )
                        session.add(company_match)
                        match_count += 1

                        # Send notification for high-confidence matches
                        if match_percentage > 0.7:
                            try:
                                await send_recommendation_notification(
                                    company_vat_number=company.vat_number,
                                    publication_id=publication.publication_workspace_id,
                                    publication_title=PublicationConverter.get_descr_as_str(
                                        publication.dossier.titles
                                    ),
                                    publication_submission_deadline=publication.vault_submission_deadline,
                                )
                                notification_count += 1
                            except Exception as e:
                                logging.error(
                                    "Error sending notification for publication %s: %s: %s",
                                    publication.publication_workspace_id,
                                    type(e).__name__, e, exc_info=True,
                                )

                except Exception as e:
                    logging.error(
                        "Error processing publication %s: %s: %s",
                        publication.publication_workspace_id,
                        type(e).__name__, e, exc_info=True,
                    )
                    continue

            # Commit all changes
            await asyncio.to_thread(session.commit)

            # Send a welcome notification with summary
            if match_count > 0:
                await send_welcome_notification_with_summary(
                    company_vat_number, match_count, notification_count
                )

            logging.info(
                f"Completed background recommendation generation for company {company_vat_number}. "
                f"Created {match_count} matches, sent {notification_count} notifications"
            )

    except Exception as e:
        logging.error(f"Error in background recommendation generation: {e}")
