import datetime
import requests
import time

from bsoclinicaltrials.server.main.logger import get_logger
from bsoclinicaltrials.server.main.strings import strip_accents
from bsoclinicaltrials.server.main.utils import my_parse_date
from bsoclinicaltrials.server.main.utils_swift import get_objects, set_objects


container = "clinical-trials"
logger = get_logger(__name__)

CTIS_API_URL = "https://euclinicaltrials.eu/ctis-public-api"
# Code of France among the member states concerned (msc) of CTIS. The French outermost regions (Guadeloupe,
# Martinique, French Guiana, Réunion, Mayotte, Saint-Martin) belong to the EU: their trials are authorised by France.
FRANCE_MSC_CODE = 250
# The CTIS public API serves at most 10,000 results per search: beyond, it returns empty pages with "showWarning"
MAX_SEARCH_RESULTS = 10000
NB_HARVEST_ATTEMPTS = 3


def post_search(criteria, page, per_page):
    r = requests.post(f"{CTIS_API_URL}/search", verify=False, json={
        "pagination": {"page": page, "size": per_page},
        "sort": {"property": "ctNumber", "direction": "ASC"},
        "searchCriteria": criteria,
    })
    r.raise_for_status()
    return r.json()


def count_search(criteria):
    return post_search(criteria, page=1, per_page=1).get("pagination", {}).get("totalRecords", 0)


def search(criteria, per_page=400):
    # All the results of a search, which must be under the cap of the API
    cts = []
    page = 0
    while True:
        page += 1
        response = post_search(criteria, page, per_page)
        nb_results = response.get("pagination", {}).get("totalRecords", 0)
        if response.get("showWarning") or nb_results > MAX_SEARCH_RESULTS:
            raise Exception(f"CTIS search {criteria} exceeds the {MAX_SEARCH_RESULTS} results served by the API")
        cts += response.get("data", [])
        if not response.get("pagination", {}).get("nextPage"):
            break
    return cts


def search_france():
    # The search of the French trials is split by status, each part staying under the cap of the API.
    # The parts must add up to the number of French trials: otherwise, a status is missing from STATUS_CODE_MAPPING,
    # or some trials changed status during the search, which is then done again.
    for attempt in range(1, NB_HARVEST_ATTEMPTS + 1):
        nb_expected = count_search({"msc": [FRANCE_MSC_CODE]})
        cts = {}
        for status_code in STATUS_CODE_MAPPING:
            for ct in search({"msc": [FRANCE_MSC_CODE], "status": [status_code]}):
                cts[ct["ctNumber"]] = ct
        logger.debug(f"CTIS: {len(cts)} French trials collected by status, {nb_expected} expected (attempt {attempt})")
        if len(cts) == nb_expected:
            return [cts[ct_number] for ct_number in sorted(cts)]
    raise Exception(f"CTIS: {len(cts)} French trials collected by status instead of {nb_expected}. "
                    "Check that every CTIS status code is in STATUS_CODE_MAPPING.")


def harvest():
    # 1. Collect the French clinical trials
    cts = search_france()
    # 2. For each French clinical trial, find detailed metadata
    cts_fr = []
    for ct in cts:
        r = requests.get(f"{CTIS_API_URL}/retrieve/{ct.get('ctNumber')}", verify=False)
        cts_fr.append(r.json())
        time.sleep(1)
    # 3. Save it in Object Storage
    today = datetime.date.today()
    set_objects(cts_fr, container, f"ctis_raw_{today}.json.gz")
    return cts_fr


# CTIS public trial status codes (field "ctPublicStatusCode" of the retrieve API), with the labels
# of the CTIS public portal, mapped to the ClinicalTrials.gov vocabulary used in the BSO.
STATUS_CODE_MAPPING = {
    1: "Not yet recruiting",  # Under evaluation
    2: "Not yet recruiting",  # Authorised, recruitment pending
    3: "Recruiting",  # Authorised, recruiting
    4: "Recruiting",  # Ongoing, recruiting
    5: "Active, not recruiting",  # Ongoing, recruitment ended
    6: "Suspended",  # Temporarily halted
    7: "Suspended",  # Suspended
    8: "Completed",  # Ended ("Terminated" when ended early, see get_status)
    9: "Withdrawn",  # Expired: no participant included within the validity of the authorisation
    10: "Withdrawn",  # Revoked
    11: "Not authorised",  # Not authorised
    12: "Withdrawn",  # Cancelled
}
# Fallback on the status label when the code is missing
STATUS_LABEL_MAPPING = {
    "Authorised, not started": "Not yet recruiting",
    "Authorised, recruitment pending": "Not yet recruiting",
    "Authorised, recruiting": "Recruiting",
    "Ongoing, not yet recruiting": "Not yet recruiting",
    "Ongoing, recruiting": "Recruiting",
    "Ongoing, recruitment ended": "Active, not recruiting",
    "Halted": "Suspended",
    "Temporarily halted": "Suspended",
    "Suspended": "Suspended",
    "Ended": "Completed",
    "Expired": "Withdrawn",
    "Revoked": "Withdrawn",
    "Not authorised": "Not authorised",
    "Cancelled": "Withdrawn",
}


def is_early_terminated(ct):
    # The trial ended early in at least one member state, and ended normally in none
    trial_events = (ct.get("events") or {}).get("trialEvents") or []
    early_termination = any(msc.get("earlyTerminationReason") for msc in trial_events)
    normal_end = any(event.get("notificationType") == "END_OF_TRIAL"
                     for msc in trial_events for event in (msc.get("events") or []))
    return early_termination and not normal_end


def get_status(ct):
    status = STATUS_CODE_MAPPING.get(ct.get("ctPublicStatusCode"))
    if status is None:
        status = STATUS_LABEL_MAPPING.get(ct.get("ctPublicStatus") or ct.get("ctStatus"))
    if status is None:
        logger.debug(f"CTIS: unknown status for {ct.get('ctNumber')}: {ct.get('ctPublicStatusCode')} {ct.get('ctStatus')}")
        return None
    if status == "Completed" and is_early_terminated(ct):
        return "Terminated"
    return status


def parse_ctis(ct):
    if ct.get("ctNumber") is None:
        return
    res = {
        "CTIS": ct.get("ctNumber"),
        "id": ct.get("ctNumber"),
    }
    trial_identifiers = ct.get("authorizedApplication", {}).get("authorizedPartI", {}).get(
        "trialDetails", {}).get("clinicalTrialIdentifiers", {})
    res["title"] = trial_identifiers.get("fullTitle") or trial_identifiers.get("publicTitle")
    res["study_start_date"] = ct.get("startDateEU")
    countries = ct.get("authorizedApplication", {}).get("authorizedPartsII", [])
    if len(countries) == 0:
        logger.debug(f"CTIS: No country authorized for {ct.get('ctNumber')}")
    res["enrollment_count"] = sum([country.get("recruitmentSubjectCount", 0) for country in countries])
    # Location countries: the member states concerned, the countries of the trial sites (a site may be in a French
    # outermost region, as Guadeloupe) and the countries outside the EEA ("rest of the world"), named as in
    # ClinicalTrials.gov (lowercase, without accents)
    location_countries = [(country.get("mscInfo") or {}).get("countryName") for country in countries]
    location_countries += [((site.get("organisationAddressInfo") or {}).get("address") or {}).get("countryName")
                           for country in countries for site in (country.get("trialSites") or [])]
    location_countries += [row_country.get("name") for row_country in (
        ct.get("authorizedApplication", {}).get("authorizedPartI", {}).get("rowCountriesInfo") or [])]
    res["location_country"] = sorted(set([strip_accents(c).lower() for c in location_countries if c]))
    # Results
    results = ct.get("results", {})
    results = results.get("summaryResults", []) + results.get(
        "laypersonResults", []) + results.get("clinicalStudyReports", [])
    res["has_results"] = len(results) > 0
    res["has_results_or_publications"] = res["has_results"]
    if len(results) > 0:
        dates = [result.get("createdOn") for result in results]
        dates.sort()
        res["results_first_submit_date"] = my_parse_date(dates[0])
    res["acronym"] = ct.get("authorizedApplication", {}).get("authorizedPartI", {}).get(
        "trialDetails", {}).get("clinicalTrialIdentifiers", {}).get("shortTitle")
    # External ids
    other_ids = []
    nct_id = ct.get("authorizedApplication", {}).get("authorizedPartI", {}).get("trialDetails", {}).get(
        "clinicalTrialIdentifiers", {}).get("secondaryIdentifyingNumbers", {}).get("nctNumber", {}).get("number")
    if nct_id:
        other_id = {"id": nct_id, "source": "CTIS", "type": "NCTId"}
        other_ids.append(other_id)
        res["NCTId"] = nct_id
    who_id = ct.get("authorizedApplication", {}).get("authorizedPartI", {}).get("trialDetails", {}).get(
        "clinicalTrialIdentifiers", {}).get("secondaryIdentifyingNumbers", {}).get("whoUniversalTrialNumber", {}).get("number")
    if who_id:
        other_id = {"id": who_id, "source": "CTIS", "type": "WHO_UTN"}
        other_ids.append(other_id)
        res["WHO"] = who_id
    isrctn_id = ct.get("authorizedApplication", {}).get("authorizedPartI", {}).get("trialDetails", {}).get(
        "clinicalTrialIdentifiers", {}).get("secondaryIdentifyingNumbers", {}).get("isrctnNumber", {}).get("number")
    if isrctn_id:
        other_id = {"id": isrctn_id, "source": "CTIS", "type": "ISRCTN_NUMBER"}
        other_ids.append(other_id)
        res["ISRCTN"] = isrctn_id
    additional_ids = ct.get("authorizedApplication", {}).get("authorizedPartI", {}).get("trialDetails", {}).get(
        "clinicalTrialIdentifiers", {}).get("secondaryIdentifyingNumbers", {}).get("additionalRegistries", [])
    for additional_id in additional_ids:
        id = additional_id.get("number")
        if id and id != "N/A":
            other_id = {"id": id, "source": "CTIS",
                        "type": additional_id.get("otherRegistryName")}
            other_ids.append(other_id)
    # EudraCT number of the trials transitioned from the Directive 2001/20/EC to CTIS
    eudract_id = (ct.get("authorizedApplication", {}).get("eudraCt") or {}).get("eudraCtCode")
    if eudract_id:
        other_id = {"id": eudract_id, "source": "CTIS", "type": "EUDRACT_NUMBER"}
        other_ids.append(other_id)
        res["eudraCT"] = eudract_id
    # The "short title" of CTIS is the sponsor's protocol code (searched by the "protocolCode" criterion of the API)
    protocol_code = trial_identifiers.get("shortTitle")
    if protocol_code:
        other_ids.append({"id": protocol_code, "source": "CTIS", "type": "org_study_id"})
    if len(other_ids) > 0:
        res["other_ids"] = other_ids
    # Lead sponsor
    sponsors = ct.get("authorizedApplication", {}).get(
        "authorizedPartI", {}).get("sponsors", [])
    primary_sponsors = [s for s in sponsors if s.get("primary", False) is True]
    if len(primary_sponsors) > 0:
        public_contacts = primary_sponsors[0].get("publicContacts", [])
        if len(public_contacts) > 0:
            res["lead_sponsor"] = public_contacts[0].get("organisation", {}).get("name")
    application_infos = [t for t in ct.get("authorizedApplication", {}).get("applicationInfo", []) if t.get("type") == "INITIAL"]
    if len(application_infos) > 0:
        res["study_first_submit_date"] = my_parse_date(application_infos[0].get("submissionDate"))
    res["study_completion_date"] = my_parse_date(ct.get("endDateEU"))
    res["status"] = get_status(ct)
    res["study_type"] = "Interventional"
    res["intervention_type_raw"] = ["DRUG (presumed)"]
    res["intervention_type"] = "DRUG (presumed)"
    return res


def parse(harvested_data, harvest_date=None):
    if harvest_date is None:
        today = datetime.date.today()
        harvest_date = f"{today}"
    parsed_data = []
    for ct in harvested_data:
        parsed = parse_ctis(ct)
        if parsed:
            parsed_data.append(parsed)
    set_objects(parsed_data, container, f"ctis_parsed_{harvest_date}.json.gz")
    return {
        "status": "ok",
        "harvest_date": f"{harvest_date}",
        "source": "ctis",
        "nb_studies_harvested": len(harvested_data),
        "nb_studies_parsed": len(parsed_data)
    }


def harvest_parse_ctis(to_harvest=True, to_parse=True, harvest_dates=[]):
    response = {}
    for harvest_date in harvest_dates:
        if to_harvest:
            harvested_data = harvest()
        else:
            harvested_data = get_objects(container, f"ctis_raw_{harvest_date}.json.gz")
        if to_parse:
            response = parse(harvested_data, harvest_date)
    return response
