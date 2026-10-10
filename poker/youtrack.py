import httpx


async def fetch_issue_state(issue_id: str, config: dict) -> str | None:
    """Queries YouTrack REST API to fetch the current State of an issue."""
    yt_config = config.get("youtrack", {})
    base_url = yt_config.get("base_url")
    token = yt_config.get("token")
    if not base_url or not token:
        print("[WARN] YouTrack base_url or token missing from config; cannot query issue state")
        return None

    url = f"{base_url.rstrip('/')}/api/issues/{issue_id}?fields=customFields(name,value(name))"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
    }
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(url, headers=headers)
            if resp.status_code != 200:
                print(f"[WARN] Failed to fetch issue state from YouTrack (HTTP {resp.status_code}): {resp.text}")
                return None
            data = resp.json()
            for field in data.get("customFields", []):
                if field.get("name") == "State":
                    return (field.get("value") or {}).get("name")
    except Exception as e:
        print(f"[ERROR] Exception while fetching issue state from YouTrack: {e}")
        return None


async def fetch_issue_assignee(issue_id: str, config: dict) -> str | None:
    """Queries YouTrack REST API to fetch the current Assignee login of an issue."""
    yt_config = config.get("youtrack", {})
    base_url = yt_config.get("base_url")
    token = yt_config.get("token")
    if not base_url or not token:
        print("[WARN] YouTrack base_url or token missing from config; cannot query assignee")
        return None

    url = f"{base_url.rstrip('/')}/api/issues/{issue_id}?fields=customFields(name,value(name))"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
    }
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(url, headers=headers)
            if resp.status_code != 200:
                print(f"[WARN] Failed to fetch issue assignee from YouTrack (HTTP {resp.status_code}): {resp.text}")
                return None
            data = resp.json()
            for field in data.get("customFields", []):
                if field.get("name") == "Assignee":
                    return (field.get("value") or {}).get("name")
    except Exception as e:
        print(f"[ERROR] Exception while fetching issue assignee from YouTrack: {e}")
        return None
