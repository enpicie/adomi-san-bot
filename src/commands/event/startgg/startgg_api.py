import re
import boto3
import requests

import constants
import commands.event.startgg.startgg_graphql as startgg_graphql
from commands.event.startgg.models.startgg_event import StartggEvent

STARTGG_API_URL = "https://api.start.gg/gql/alpha"

# MIRROR: jobs/deferred_worker/worker_startgg_api.py STARTGG_UNAVAILABLE_MESSAGE
STARTGG_UNAVAILABLE_MESSAGE = "😔 I couldn't get a response from start.gg. Please try again in a few minutes."
STARTGG_EVENT_NOT_FOUND_MESSAGE = (
    "😔 I couldn't find that event on start.gg. Check that the link points to an event in a tournament, "
    "like https://www.start.gg/tournament/midweek-melting/event/mbaacc-double-elim"
)


_startgg_api_token: str | None = None

_secretsmanager_client = None

def _get_secretsmanager_client():
    """Returns the shared Secrets Manager client, creating it on first use."""
    global _secretsmanager_client
    if _secretsmanager_client is None:
        _secretsmanager_client = boto3.client("secretsmanager", region_name=constants.AWS_REGION)
    return _secretsmanager_client

def _get_startgg_api_token() -> str:
    global _startgg_api_token
    if _startgg_api_token is None:
        response = _get_secretsmanager_client().get_secret_value(SecretId=constants.STARTGG_SECRET_NAME)
        _startgg_api_token = response["SecretString"]
    return _startgg_api_token

_STARTGG_SLUG_PATTERN = re.compile(r"tournament/[^/]+/event/[^/]+")

def extract_startgg_slug(startgg_link: str) -> str | None:
    """Extracts 'tournament/<t>/event/<e>' from a start.gg URL, or None if not found."""
    match = _STARTGG_SLUG_PATTERN.search(startgg_link)
    return match.group(0) if match else None

def is_valid_startgg_url(startgg_link: str) -> bool:
    return extract_startgg_slug(startgg_link) is not None

def _post_graphql(variables: dict, query: str, headers: dict) -> requests.Response:
    """Executes a start.gg GraphQL request and returns the response."""
    print(f"[startgg] POST {STARTGG_API_URL} | variables: {variables}")
    response = requests.post(
        url=STARTGG_API_URL,
        json={"query": query, "variables": variables},
        headers=headers,
        timeout=10
    )
    print(f"[startgg] Response status: {response.status_code} | body length: {len(response.text)}")
    return response

# Hard safety cap on entrant pagination: 20 pages * 75 perPage = 1500 entrants.
_MAX_ENTRANT_PAGES = 20

def query_startgg_event(tourney_url: str) -> StartggEvent:
    """
    Executes the start.gg GraphQL query and returns a populated StartggEvent object.
    Pages through entrants (75 per page) until all entrants are fetched.
    """
    headers = {"Authorization": f"Bearer {_get_startgg_api_token()}"}
    slug = extract_startgg_slug(tourney_url)

    event_data = None
    all_nodes = []
    page = 1

    while True:
        variables = {"slug": slug, "page": page}

        try:
            response = _post_graphql(variables, startgg_graphql.EVENT_PARTICIPANTS_QUERY, headers)
            if not response.ok:
                print(f"[startgg] Error querying event: status {response.status_code}, body: {response.text[:2000]}")
            response.raise_for_status()
        except requests.RequestException as e:
            print(f"[startgg] Request failed querying event slug '{slug}': {type(e).__name__}")
            raise ValueError(STARTGG_UNAVAILABLE_MESSAGE) from e

        data = response.json()
        if "errors" in data:
            print(f"[startgg] GraphQL errors for slug '{tourney_url}': {data['errors']}")

        page_event = data["data"]["event"]
        if event_data is None:
            event_data = page_event

        nodes = ((page_event or {}).get("entrants") or {}).get("nodes") or []
        all_nodes.extend(nodes)

        total = ((event_data or {}).get("entrants") or {}).get("pageInfo", {}).get("total") or 0

        if len(all_nodes) >= total or not nodes:
            break

        if page >= _MAX_ENTRANT_PAGES:
            print(
                f"[startgg] WARNING: entrant pagination cap of {_MAX_ENTRANT_PAGES} pages reached for "
                f"slug '{tourney_url}'; truncating at {len(all_nodes)} of {total} entrants"
            )
            break

        page += 1

    if event_data is None:
        print(f"[startgg] No event found for slug '{slug}'")
        raise ValueError(STARTGG_EVENT_NOT_FOUND_MESSAGE)

    if event_data.get("entrants") is not None:
        event_data["entrants"]["nodes"] = all_nodes

    return StartggEvent.from_dict(event_data)
