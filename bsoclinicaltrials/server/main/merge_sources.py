import pandas as pd
import re

from bsoclinicaltrials.server.main.logger import get_logger
from bsoclinicaltrials.server.main.strings import strip_accents
from bsoclinicaltrials.server.main.utils import get_millesime
from bsoclinicaltrials.server.main.utils_swift import get_objects, set_objects

logger = get_logger(__name__)


def get_each_sources(dates_ct: list, dates_euctr: list, dates_ctis: list) -> dict:
    raw_trials = {
        "NCTId": {},
        "CTIS": {},
        "eudraCT": {},
    }

    for date_ct in dates_ct:
        logger.debug(f'getting clinicaltrials data from {date_ct}')
        df_ct = pd.DataFrame(get_objects("clinical-trials", f"clinical_trials_parsed_{date_ct}.json.gz"))
        df_ct['source'] = 'clinical_trials'
        raw_trials['NCTId'][date_ct] = df_ct.to_dict(orient='records')
        nb_ct_clinical_trials = len(raw_trials['NCTId'][date_ct])
        logger.debug(f"Nb CT from clinical_trials: {nb_ct_clinical_trials}")

    for date_ctis in dates_ctis:
        logger.debug(f'getting ctis data from {date_ctis}')
        df_ctis = pd.DataFrame(get_objects("clinical-trials", f"ctis_parsed_{date_ctis}.json.gz"))
        df_ctis['source'] = 'ctis'
        raw_trials['CTIS'][date_ctis] = df_ctis.to_dict(orient='records')
        nb_ct_ctis = len(raw_trials['CTIS'][date_ctis])
        logger.debug(f"Nb CT from ctis: {nb_ct_ctis}")

    for date_euctr in dates_euctr:
        logger.debug(f'getting euctr data from {date_euctr}')
        df_euctr = pd.DataFrame(get_objects("clinical-trials", f"euctr_parsed_{date_euctr}.json.gz"))
        df_euctr['source'] = 'euctr'
        raw_trials['eudraCT'][date_euctr] = df_euctr.to_dict(orient='records')
        nb_ct_euctr = len(raw_trials['eudraCT'][date_euctr])
        logger.debug(f"Nb CT from euctr: {nb_ct_euctr}")

    return raw_trials


def merge_all(dates_ct, dates_euctr, dates_ctis):
    sources = ["NCTId", "CTIS", "eudraCT"]
    date_ct = max(dates_ct)
    date_euctr = max(dates_euctr)
    date_ctis = max(dates_ctis)
    raw_trials2 = get_each_sources(dates_ct, dates_euctr, dates_ctis)
    raw_trials = {}
    raw_trials["NCTId"] = raw_trials2["NCTId"][date_ct]
    raw_trials["CTIS"] = raw_trials2["CTIS"][date_ctis]
    raw_trials["eudraCT"] = raw_trials2["eudraCT"][date_euctr]
    # A CTIS application may be resubmitted under the same number with a new suffix (e.g. 2022-500535-36-00,
    # not authorised, then 2022-500535-36-01): only the latest version is kept, and the references to the
    # former versions are redirected to it
    raw_trials["CTIS"] = keep_latest_ctis_versions(raw_trials["CTIS"])
    latest_ctis = {get_ctis_base(ct["CTIS"]): ct["CTIS"] for ct in raw_trials["CTIS"]}
    for ct in raw_trials["NCTId"] + raw_trials["eudraCT"]:
        if is_valid_id(ct.get("CTIS")):
            ct["CTIS"] = latest_ctis.get(get_ctis_base(ct["CTIS"]), ct["CTIS"])
    # Create dict to historicize the references
    historicize = {}
    for id_type in raw_trials2:
        historicize[id_type] = {}
        for date in raw_trials2[id_type]:
            if date in [date_ct, date_euctr, date_ctis]:
                continue
            historicize[id_type][date] = {}
            for ct in raw_trials2[id_type][date]:
                historicize[id_type][date][ct.get(id_type)] = {}
                references = ct.get("references", [])
                if len(references) > 0:
                    # Backward compatibility with ClinicalTrials data model v1
                    # See https://clinicaltrials.gov/data-api/about-api/api-migration
                    references2 = []
                    for reference in references:
                        if "ReferenceType" in reference:
                            reference2 = reference
                            for field in ["ReferenceCitation", "ReferencePMID", "ReferenceType"]:
                                if field in reference:
                                    new_field_name = field.lower().replace("reference", "")
                                    reference2[new_field_name] = reference[field]
                                    del reference2[field]
                            references2.append(reference2)
                        else:
                            references2.append(reference)
                    historicize[id_type][date][ct.get(id_type)]["references"] = references2
                else:
                    historicize[id_type][date][ct.get(id_type)]["references"] = []
                for boolean_field in ["has_results", "has_results_or_publications"]:
                    historicize[id_type][date][ct.get(id_type)][boolean_field] = ct.get(boolean_field, False)
                    if historicize[id_type][date][ct.get(id_type)][boolean_field] is None:
                        historicize[id_type][date][ct.get(id_type)][boolean_field] = False
                historicize[id_type][date][ct.get(id_type)]["results_first_submit_date"] = ct.get("results_first_submit_date")
    # Each field is transformed (transform_ct function) to become a list of elements, each element with a source.
    # After merge, the untransform_ct function turns back to a proper schema.
    ct_transformed = {}
    for k in raw_trials:
        ct_transformed[k] = {}
        for ct in raw_trials[k]:
            ct_transformed[k][ct[k]] = transform_ct(ct)
    # Records of the different registries describing the same trial are merged together.
    # Each record belongs to a single group, so no further deduplication is needed.
    all_ct_final_dedup = []
    for records, nodes in get_components(raw_trials, sources):
        ct_merge = {}
        for id_type, ct_id in records:
            ct_merge = merge_ct(ct_merge, ct_transformed[id_type][ct_id])
        ct = untransform_ct(ct_merge)
        # Registry ids are the ids of the merged records, or references to records that were not harvested.
        # A reference to a record merged in another trial is a wrong cross-reference, and is removed.
        for id_type in sources:
            own_ids = [ct_id for record_id_type, ct_id in records if record_id_type == id_type]
            if len(own_ids) > 0:
                ct[id_type] = own_ids[0]
            elif ct.get(id_type) is not None and (id_type, ct[id_type]) not in nodes:
                del ct[id_type]
        all_ct_final_dedup.append(ct)
    snapshot_date = max(date_ct, date_euctr, date_ctis)
    snapshot_millesime = get_millesime(snapshot_date.replace("-", ""))
    for ct in all_ct_final_dedup:
        ct["snapshot_date"] = snapshot_date
        ct["results_details"] = { snapshot_millesime: {}}
        if "has_results" in ct:
            ct["results_details"][snapshot_millesime]["has_results"] = ct.get("has_results")
            del ct["has_results"]
        if "references" in ct:
            ct["results_details"][snapshot_millesime]["references"] = ct.get("references")
            del ct["references"]
        if "results_first_submit_date" in ct:
            ct["results_details"][snapshot_millesime]["results_first_submit_date"] = ct.get("results_first_submit_date")
            del ct["results_first_submit_date"]
        if "has_results_or_publications" in ct:
            ct["results_details"][snapshot_millesime]["has_results_or_publications"] = ct.get("has_results_or_publications")
            del ct["has_results_or_publications"]
        # Results history: for each past millesime, the entries of the different registries of the trial are combined,
        # so that a registry without publications (EUCTR, CTIS) does not hide the publications of ClinicalTrials.gov.
        # For a registry, the latest harvest of the millesime is used. The current millesime is never overwritten.
        history = {}
        for source in sources:
            if not ct.get(source):
                continue
            for date in sorted(historicize[source]):
                date_millesime = get_millesime(date.replace("-", ""))
                entry = historicize[source][date].get(ct.get(source))
                if entry and date_millesime != snapshot_millesime:
                    history.setdefault(date_millesime, {})[source] = entry
        for date_millesime, entries in history.items():
            ct["results_details"][date_millesime] = merge_history_entries(list(entries.values()))
    set_objects(all_ct_final_dedup, "clinical-trials", f"merged_ct_{snapshot_date}.json.gz")
    return all_ct_final_dedup


def get_ctis_base(ctis_id):
    # CTIS number without its resubmission suffix: 2022-500535-36-01 -> 2022-500535-36
    match = re.match(r"^(\d{4}-\d{6}-\d{2})-(\d{2})$", ctis_id.strip()) if isinstance(ctis_id, str) else None
    return match.group(1) if match else ctis_id


def keep_latest_ctis_versions(cts):
    latest = {}
    for ct in cts:
        base = get_ctis_base(ct["CTIS"])
        if base not in latest or ct["CTIS"] > latest[base]["CTIS"]:
            latest[base] = ct
    former_versions = [ct for ct in cts if latest[get_ctis_base(ct["CTIS"])] is not ct]
    for former in former_versions:
        ct = latest[get_ctis_base(former["CTIS"])]
        other_ids = ct.get("other_ids") if isinstance(ct.get("other_ids"), list) else []
        ct["other_ids"] = other_ids + [{"id": former["CTIS"], "source": "CTIS", "type": "CTIS_FORMER_VERSION"}]
        # The links declared by the former version are kept, if the latest one does not declare any
        for id_type in ["NCTId", "eudraCT"]:
            if not is_valid_id(ct.get(id_type)) and is_valid_id(former.get(id_type)):
                ct[id_type] = former[id_type]
    logger.debug(f"{len(former_versions)} former versions of resubmitted CTIS trials removed")
    return [ct for ct in cts if latest[get_ctis_base(ct["CTIS"])] is ct]


def is_true(x):
    # Python or numpy boolean (NaN and None are not true)
    return pd.api.types.is_bool(x) and bool(x)


def merge_history_entries(entries):
    # Entries of the same millesime from several registries: union of the references, results if any registry has some
    merged = {"references": [], "has_results": False, "has_results_or_publications": False, "results_first_submit_date": None}
    for entry in entries:
        for reference in entry.get("references") or []:
            if reference not in merged["references"]:
                merged["references"].append(reference)
        for boolean_field in ["has_results", "has_results_or_publications"]:
            merged[boolean_field] = merged[boolean_field] or is_true(entry.get(boolean_field))
        dates = [d for d in [merged["results_first_submit_date"], entry.get("results_first_submit_date")] if isinstance(d, str)]
        merged["results_first_submit_date"] = min(dates) if len(dates) > 0 else None
    return merged


def untransform_ct(ct):
    list_of_dict = ["other_ids", "references"]
    list_of_str = ["collaborators", "intervention_type_raw", "location_country", "location_facility", "publications_result", "sponsor_collaborators"]
    new_ct = {}
    all_sources = [e["source"] for e in ct["source"]]
    all_sources.sort()
    new_ct["all_sources"] = all_sources
    for f in ct:
        if f == "source":
            continue
        elif len(ct[f]) == 0:
            new_ct[f] = None
        elif f in list_of_dict:
            new_ct[f] = ct[f]
        elif f in list_of_str:
            # Same value from several sources (e.g. location_country from ClinicalTrials.gov and CTIS) kept once
            new_ct[f] = list(dict.fromkeys([elt[f] for elt in ct[f]]))
        elif len(ct[f]) == 1:
            new_ct[f] = ct[f][0][f]
        else:
            possibilities = [ct[f][i][f] for i in range(0, len(ct[f])) if f in ct[f][i]]
            if isinstance(possibilities[0], bool):
                new_ct[f] = any(possibilities)  # at least one True
            else:
                priority = CTIS_FIRST_PRIORITY if f in CTIS_FIRST_FIELDS else DEFAULT_PRIORITY
                new_ct[f] = get_by_priority(ct[f], f, priority)
    # ClinicalTrials.gov dates are kept when they are actual. Otherwise (estimated or no type), the date
    # notified in CTIS, always an actual one, is used.
    for date_field in ["study_start_date", "study_completion_date"]:
        ctis_dates = [elt[date_field] for elt in ct.get(date_field, []) if elt.get("source") == "ctis" and date_field in elt]
        date_type = new_ct.get(f"{date_field}_type")
        if len(ctis_dates) > 0 and not (isinstance(date_type, str) and date_type.upper() == "ACTUAL"):
            new_ct[date_field] = ctis_dates[0]
            new_ct[f"{date_field}_type"] = "ACTUAL"
    return new_ct


# Source used when the sources disagree on a field
DEFAULT_PRIORITY = ["clinical_trials", "ctis", "euctr"]
# CTIS holds the status notified by the sponsor to the member states, which is more up to date
CTIS_FIRST_FIELDS = ["status"]
CTIS_FIRST_PRIORITY = ["ctis", "clinical_trials", "euctr"]


def get_by_priority(elements, field, priority):
    candidates = [elt for elt in elements if field in elt]
    # sorted is stable: for a given source, the first element is kept
    candidates = sorted(candidates, key=lambda elt: priority.index(elt.get("source")) if elt.get("source") in priority else len(priority))
    return candidates[0][field]


def is_valid_id(x):
    return isinstance(x, str) and len(x.strip()) > 0


# Registries whose records are also linked by the sponsor's protocol code
PROTOCOL_CODE_LINKED_REGISTRIES = [("NCTId", "CTIS"), ("eudraCT", "CTIS")]
MIN_TITLE_SIMILARITY = 0.5


def get_protocol_codes(ct):
    # Sponsor's protocol codes of a record (ClinicalTrials.gov org study id, EUCTR A.4.1, CTIS short title),
    # normalized, and only when distinctive enough: at least 5 characters, with letters and digits
    codes = set()
    other_ids = ct.get("other_ids")
    for other_id in (other_ids if isinstance(other_ids, list) else []):
        if isinstance(other_id, dict) and other_id.get("type") == "org_study_id":
            code = re.sub(r"[^A-Z0-9]", "", str(other_id.get("id")).upper())
            if len(code) >= 5 and re.search(r"[A-Z]", code) and re.search(r"[0-9]", code) and not code.startswith("NCT"):
                codes.add(code)
    return codes


def get_title_tokens(title):
    if not isinstance(title, str):
        return set()
    return set([w for w in re.findall(r"[a-z0-9]+", strip_accents(title).lower()) if len(w) >= 4])


def are_titles_similar(title1, title2):
    tokens1, tokens2 = get_title_tokens(title1), get_title_tokens(title2)
    if len(tokens1) == 0 or len(tokens2) == 0:
        return False
    return len(tokens1 & tokens2) / min(len(tokens1), len(tokens2)) >= MIN_TITLE_SIMILARITY


def get_protocol_code_links(raw_trials):
    # Records of two registries sharing a protocol code, which is carried by a single record in each registry,
    # and with similar titles (the same code may be used by different sponsors)
    records_by_code = {}
    for id_type in set([id_type for pair in PROTOCOL_CODE_LINKED_REGISTRIES for id_type in pair]):
        records_by_code[id_type] = {}
        for ct in raw_trials[id_type]:
            for code in get_protocol_codes(ct):
                records_by_code[id_type].setdefault(code, []).append(ct)
    links = []
    for id_type1, id_type2 in PROTOCOL_CODE_LINKED_REGISTRIES:
        for code, cts1 in records_by_code[id_type1].items():
            cts2 = records_by_code[id_type2].get(code, [])
            if len(cts1) == 1 and len(cts2) == 1 and are_titles_similar(cts1[0].get("title"), cts2[0].get("title")):
                links.append(((id_type1, cts1[0][id_type1]), (id_type2, cts2[0][id_type2])))
    return links


def get_components(raw_trials, sources):
    """Group the records of the different registries that describe the same trial.
    Each record is linked to the ids it references in the other registries, and linked records are grouped,
    even indirectly (NCTId <-> eudraCT <-> CTIS). A group never gathers two records of the same registry:
    a link that would do so comes from a wrong cross-reference and is ignored. The most reliable links are
    applied first: links declared by both records, then transitions from EudraCT to CTIS, then the others,
    and lastly the links by protocol code, for records without any cross-reference."""
    records = set()
    links = []
    for id_type in sources:
        for ct in raw_trials[id_type]:
            node = (id_type, ct[id_type])
            records.add(node)
            for other_id_type in sources:
                if other_id_type != id_type and is_valid_id(ct.get(other_id_type)):
                    links.append((node, (other_id_type, ct[other_id_type])))
    links_set = set(links)

    def get_link_rank(link):
        node, other_node = link
        if (other_node, node) in links_set:
            return 0
        if node[0] == "CTIS" and other_node[0] == "eudraCT":
            return 1
        return 2

    # Union-find on (id_type, id) nodes, with the registries that have a record in each group
    parent = {}
    registries = {}

    def find(node):
        if node not in parent:
            parent[node] = node
            registries[node] = {node[0]} if node in records else set()
        root = node
        while parent[root] != root:
            root = parent[root]
        while parent[node] != root:
            parent[node], node = root, parent[node]
        return root

    def link(node1, node2):
        root1, root2 = find(node1), find(node2)
        if root1 == root2:
            return None
        if registries[root1] & registries[root2]:
            logger.debug(f"Link {node1} -> {node2} ignored, as it would merge two records of the same registry")
            return False
        parent[root2] = root1
        registries[root1] |= registries.pop(root2)
        return True

    # sorted is stable: for a given rank, links are applied in the order of the sources
    results = [link(node1, node2) for node1, node2 in sorted(links, key=get_link_rank)]
    logger.debug(f"{results.count(False)} links between registries ignored")
    results = [link(node1, node2) for node1, node2 in get_protocol_code_links(raw_trials)]
    logger.debug(f"{results.count(True)} records merged by protocol code ({results.count(False)} links ignored)")
    # For each group: its records, ordered by source (NCTId, CTIS, eudraCT) then by input order,
    # and all its nodes (records and referenced ids)
    groups = {}
    for id_type in sources:
        for ct in raw_trials[id_type]:
            node = (id_type, ct[id_type])
            group_records = groups.setdefault(find(node), [])
            if node not in group_records:
                group_records.append(node)
    nodes = {}
    for node in parent:
        nodes.setdefault(find(node), set()).add(node)
    return [(group_records, nodes[root]) for root, group_records in groups.items()]


def transform_ct(ct_org):
    ct = {}
    if ct_org is None:
        return {}
    source = ct_org.get('source', 'missing_source')
    for field in ct_org:
        if ct_org[field] is None or (isinstance(ct_org[field], float) and pd.isna(ct_org[field])):
            continue
        if not isinstance(ct_org[field], list):
            ct[field] = [ct_org[field]]
        elif len(ct_org[field]) >= 1:
            ct[field] = ct_org[field]
        else:
            continue
        new_value = []
        for elt in ct[field]:
            if elt is None:
                continue
            if not isinstance(elt, dict):
                if pd.isnull(elt):
                    continue
                elt = {field: elt}
            if 'source' not in elt:
                elt['source'] = source
            new_value.append(elt)
        if len(new_value) > 0:
            ct[field] = new_value
    return ct


def merge_ct(ct1, ct2):
    ct = {}
    fields = list(set(list(ct1.keys()) + list(ct2.keys())))
    for f in fields:
        ct[f] = list(ct1.get(f, []))
        for e in ct2.get(f, []):
            if e not in ct[f]:
                ct[f].append(e)
    return ct
