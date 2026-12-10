"""Intégrations HubSpot (prospects ciblés) et Mailchimp (campagnes en brouillon)."""

from __future__ import annotations

import requests

HUBSPOT = "https://api.hubapi.com"


class IntegrationError(RuntimeError):
    pass


def _check(resp: requests.Response, service: str) -> dict:
    if resp.status_code >= 400:
        raise IntegrationError(f"{service} {resp.status_code} : {resp.text[:300]}")
    return resp.json() if resp.content else {}


# --- HubSpot -------------------------------------------------------------------

CONTACT_PROPS = ["email", "firstname", "lastname", "company", "lifecyclestage", "hs_email_optout"]


def hubspot_fetch_prospects(token: str, *, list_id: str = "", lifecycle_stage: str = "", limit: int = 500) -> list[dict]:
    """Récupère des prospects ciblés : membres d'une liste HubSpot, ou filtre par cycle de vie."""
    headers = {"Authorization": f"Bearer {token}"}
    contacts: list[dict] = []

    if list_id:
        ids: list[str] = []
        after = None
        while len(ids) < limit:
            params = {"limit": 100, **({"after": after} if after else {})}
            data = _check(requests.get(f"{HUBSPOT}/crm/v3/lists/{list_id}/memberships",
                                       headers=headers, params=params, timeout=30), "HubSpot")
            ids += [str(r["recordId"]) for r in data.get("results", [])]
            after = data.get("paging", {}).get("next", {}).get("after")
            if not after:
                break
        for i in range(0, len(ids), 100):
            data = _check(requests.post(f"{HUBSPOT}/crm/v3/objects/contacts/batch/read", headers=headers, json={
                "properties": CONTACT_PROPS, "inputs": [{"id": x} for x in ids[i:i + 100]],
            }, timeout=30), "HubSpot")
            contacts += data.get("results", [])
    else:
        filters = [{"propertyName": "email", "operator": "HAS_PROPERTY"}]
        if lifecycle_stage:
            filters.append({"propertyName": "lifecyclestage", "operator": "EQ", "value": lifecycle_stage})
        after = None
        while len(contacts) < limit:
            body = {"filterGroups": [{"filters": filters}], "properties": CONTACT_PROPS, "limit": 100}
            if after:
                body["after"] = after
            data = _check(requests.post(f"{HUBSPOT}/crm/v3/objects/contacts/search",
                                        headers=headers, json=body, timeout=30), "HubSpot")
            contacts += data.get("results", [])
            after = data.get("paging", {}).get("next", {}).get("after")
            if not after:
                break

    out = []
    for c in contacts[:limit]:
        p = c.get("properties", {})
        if not p.get("email") or str(p.get("hs_email_optout", "")).lower() == "true":
            continue
        out.append({
            "hubspot_id": str(c.get("id", "")),
            "email": p["email"].strip().lower(),
            "first_name": p.get("firstname") or "",
            "last_name": p.get("lastname") or "",
            "company": p.get("company") or "",
        })
    return out


def hubspot_log_email(token: str, contact_id: str, subject: str, html: str) -> None:
    """Trace l'envoi dans la timeline du contact (engagement e-mail)."""
    from datetime import datetime, timezone

    _check(requests.post(f"{HUBSPOT}/crm/v3/objects/emails", headers={"Authorization": f"Bearer {token}"}, json={
        "properties": {
            "hs_timestamp": datetime.now(timezone.utc).isoformat(),
            "hs_email_direction": "EMAIL",
            "hs_email_status": "SENT",
            "hs_email_subject": subject,
            "hs_email_html": html[:60000],
        },
        "associations": [{
            "to": {"id": contact_id},
            "types": [{"associationCategory": "HUBSPOT_DEFINED", "associationTypeId": 198}],
        }],
    }, timeout=30), "HubSpot")


# --- Mailchimp -----------------------------------------------------------------

def _mc_base(api_key: str) -> str:
    if "-" not in api_key:
        raise IntegrationError("Clé Mailchimp invalide (format attendu : xxxx-us21).")
    return f"https://{api_key.rsplit('-', 1)[1]}.api.mailchimp.com/3.0"


def mailchimp_sync_members(api_key: str, list_id: str, contacts: list[dict]) -> None:
    base, auth = _mc_base(api_key), ("any", api_key)
    for i in range(0, len(contacts), 500):
        members = [{
            "email_address": c["email"], "status_if_new": "subscribed", "status": "subscribed",
            "merge_fields": {"FNAME": c.get("first_name", ""), "LNAME": c.get("last_name", "")},
        } for c in contacts[i:i + 500]]
        _check(requests.post(f"{base}/lists/{list_id}", auth=auth,
                             json={"members": members, "update_existing": False}, timeout=60), "Mailchimp")


def mailchimp_create_draft(api_key: str, list_id: str, subject: str, preheader: str, from_name: str,
                           reply_to: str, html: str, emails: list[str] | None = None) -> str:
    """Crée une campagne Mailchimp en brouillon (rien n'est envoyé). Retourne l'id de campagne."""
    base, auth = _mc_base(api_key), ("any", api_key)
    recipients: dict = {"list_id": list_id}
    if emails:
        recipients["segment_opts"] = {"match": "any", "conditions": [
            {"condition_type": "EmailAddress", "field": "EMAIL", "op": "is", "value": e} for e in emails[:500]
        ]}
    campaign = _check(requests.post(f"{base}/campaigns", auth=auth, json={
        "type": "regular",
        "recipients": recipients,
        "settings": {"subject_line": subject, "preview_text": preheader, "title": subject,
                     "from_name": from_name or "Newsletter", "reply_to": reply_to},
    }, timeout=30), "Mailchimp")
    _check(requests.put(f"{base}/campaigns/{campaign['id']}/content", auth=auth, json={"html": html}, timeout=60),
           "Mailchimp")
    return campaign["id"]


def mailchimp_send(api_key: str, campaign_id: str) -> None:
    _check(requests.post(f"{_mc_base(api_key)}/campaigns/{campaign_id}/actions/send", auth=("any", api_key),
                         timeout=60), "Mailchimp")

