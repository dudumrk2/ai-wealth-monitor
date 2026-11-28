import firebase_admin
from firebase_admin import credentials, firestore
import os
import sys
import time
import config

# Global DB client placeholder
db = None

# Initialize Firebase Admin
def initialize_firebase():
    global db
    if firebase_admin._apps:
        if db is None:
            try:
                db = firestore.client()
            except:
                pass
        return

    # Define possible search paths for the key
    current_dir = os.path.dirname(os.path.abspath(__file__))
    project_root = os.path.dirname(current_dir)
    
    search_paths = [
        os.path.join(current_dir, "serviceAccountKey.json"),
        os.path.join(project_root, "serviceAccountKey.json"),
        os.path.join(os.getcwd(), "serviceAccountKey.json"),
        os.path.join(os.getcwd(), "backend", "serviceAccountKey.json")
    ]
    
    key_path = None
    for path in search_paths:
        exists = os.path.exists(path)
        print(f"🔍 [DB_MANAGER] Checking: {path} -> {'Found' if exists else 'Not Found'}")
        if exists:
            key_path = path
            break
            
    if key_path:
        try:
            cred = credentials.Certificate(key_path)
            firebase_admin.initialize_app(cred)
            print(f"✅ Firebase Admin initialized using {key_path}")
            db = firestore.client()
        except Exception as e:
            print(f"💥 Error initializing Firebase with credentials at {key_path}: {e}")
    else:
        print(f"❌ WARNING: Firebase serviceAccountKey.json not found in any of: {search_paths}")
        print("💡 Attempting to initialize Firebase using Application Default Credentials (suitable for Cloud Run/Render)...")
        try:
            firebase_admin.initialize_app()
            print("✅ Firebase Admin initialized using Application Default Credentials.")
            db = firestore.client()
        except Exception as e:
            print(f"💥 Error initializing Firebase with ADC: {e}")
            print("Firestore features and real Auth verification will be unavailable.")

initialize_firebase()

import json
import time

# --- IN-MEMORY CACHE FOR FIREBASE READS ---
CACHE_TTL_SECONDS = 300  # 5 minutes TTL
_family_profile_cache = {}  # uid -> (data, timestamp)
_processed_portfolio_cache = {}  # uid -> (data, timestamp)

def clear_cache_for_uid(uid: str):
    _family_profile_cache.pop(uid, None)
    _processed_portfolio_cache.pop(uid, None)
# ------------------------------------------

def get_family_profile(uid: str):
    """
    Fetch family PII, financial profile, gmail_refresh_token, and all member
    idNumbers from Firestore.

    Returns a dict with:
      - pii_data            : dict (legacy map, may be empty)
      - financial_profile   : dict
      - gmail_refresh_token : str | None
      - member_id_numbers   : list[str]  — all idNumbers across all family members
    """
    now = time.time()
    if uid in _family_profile_cache:
        cached_data, ts = _family_profile_cache[uid]
        if now - ts < CACHE_TTL_SECONDS:
            print(f"⚡ [DB_MANAGER] Family profile cache HIT for {uid}")
            return cached_data

    print(f"\n🔍 [DB_MANAGER] Fetching family profile for UID: {uid}...")
    if db is None:
        print("⚠️ [DB_MANAGER] Firestore not initialized (missing key). Skipping fetch.")
        return None
    try:
        doc_ref = db.collection("families").document(uid)
        doc = doc_ref.get()
        if not doc.exists:
            print(f"❌ [DB_MANAGER] Family profile for UID {uid} NOT FOUND.")
            return None

        data = doc.to_dict()
        # Serialise any Firestore timestamps
        for key, value in data.items():
            if hasattr(value, 'isoformat'):
                data[key] = value.isoformat()

        # ── Collect all member ID numbers ─────────────────────────────────────
        member_id_numbers: list = []

        # 1. Try `members` sub-collection first (preferred path)
        try:
            members_ref = doc_ref.collection("members")
            members_docs = members_ref.stream()
            for m_doc in members_docs:
                m_data = m_doc.to_dict() or {}
                id_num = m_data.get("idNumber", "")
                if id_num:
                    member_id_numbers.append(id_num)
                    # Also add version without leading zero
                    if id_num.startswith("0"):
                        member_id_numbers.append(id_num[1:])
            print(f"✅ [DB_MANAGER] Found {len(member_id_numbers)} ID(s) from members sub-collection.")
        except Exception as sub_err:
            print(f"⚠️ [DB_MANAGER] Could not read members sub-collection: {sub_err}")

        # 2. Fallback: legacy `pii_data` map (member1/member2 keys)
        if not member_id_numbers:
            pii_data = data.get("pii_data", {})
            for m_key in ["member1", "member2"]:
                id_num = pii_data.get(m_key, {}).get("idNumber", "")
                if id_num:
                    member_id_numbers.append(id_num)
                    if id_num.startswith("0"):
                        member_id_numbers.append(id_num[1:])
            if member_id_numbers:
                print(f"✅ [DB_MANAGER] Found {len(member_id_numbers)} ID(s) from pii_data map (fallback).")

        print(f"✅ [DB_MANAGER] Profile found for {uid}.")
        result = {
            "pii_data": data.get("pii_data", {}),
            "financial_profile": data.get("financial_profile", {}),
            "gmail_refresh_token": data.get("gmail_refresh_token"),
            "member_id_numbers": list(dict.fromkeys(member_id_numbers)),  # deduplicate, preserve order
            # Gmail search & schedule settings
            "gmail_sender_email": data.get("gmail_sender_email"),
            "gmail_subject": data.get("gmail_subject"),
            "cron_day": data.get("cron_day"),
            "cron_frequency_months": data.get("cron_frequency_months"),
            "last_fetched_at": data.get("last_fetched_at"),
            "cron_fetch_emails_enabled": data.get("cron_fetch_emails_enabled"),
            "cron_stock_prices_enabled": data.get("cron_stock_prices_enabled"),
            "cron_weekly_summary_enabled": data.get("cron_weekly_summary_enabled"),
            "cron_agent_enabled": data.get("cron_agent_enabled"),
            "telegram_chat_id": data.get("telegram_chat_id"),
        }
        _family_profile_cache[uid] = (result, time.time())
        return result
    except Exception as e:
        print(f"💥 [DB_MANAGER] Error fetching family profile: {e}")
        return None

def save_family_profile(uid: str, data: dict) -> bool:
    """Save or update a family profile in Firestore."""
    if db is None:
        return False
    try:
        db.collection("families").document(uid).set(data, merge=True)
        # Invalidate cache
        _family_profile_cache.pop(uid, None)
        return True
    except Exception as e:
        print(f"💥 [DB_MANAGER] Error saving family profile: {e}")
        return False

def get_processed_portfolio(uid: str):
    """
    Fetch the final processed portfolio from the 'portfolios' collection.
    """
    now = time.time()
    if uid in _processed_portfolio_cache:
        cached_data, ts = _processed_portfolio_cache[uid]
        if now - ts < CACHE_TTL_SECONDS:
            print(f"⚡ [DB_MANAGER] Processed portfolio cache HIT for {uid}")
            return cached_data

    print(f"\n📂 [DB_MANAGER] Fetching processed portfolio for UID: {uid}...")
    if db is None:
        print("⚠️ [DB_MANAGER] Firestore not initialized (missing key). Skipping fetch.")
        return None
    try:
        doc_ref = db.collection("portfolios").document(uid)
        doc = doc_ref.get()
        if doc.exists:
            data = doc.to_dict()
            print(f"✅ [DB_MANAGER] Processed portfolio found for {uid}")
            _processed_portfolio_cache[uid] = (data, time.time())
            return data
        else:
            print(f"❌ [DB_MANAGER] Processed portfolio for UID {uid} NOT FOUND.")
            return None
    except Exception as e:
        print(f"💥 [DB_MANAGER] Error fetching processed portfolio: {e}")
        return None

def get_all_family_uids() -> list:
    """
    Return UIDs of all family documents in Firestore that have a
    `gmail_refresh_token` field set. Used by the cron endpoint to
    automatically find and process every Gmail-enabled family.
    """
    print("\n🔍 [DB_MANAGER] Fetching all Gmail-enabled family UIDs...")
    if db is None:
        print("⚠️ [DB_MANAGER] Firestore not initialized. Skipping.")
        return []
    try:
        # Filter server-side: only families where gmail_refresh_token exists and is non-empty
        docs = (
            db.collection("families")
            .where("gmail_refresh_token", "!=", "")
            .stream()
        )
        uids = [doc.id for doc in docs if not config.is_demo_uid(doc.id)]
        print(f"✅ [DB_MANAGER] Found {len(uids)} Gmail-enabled family/families (excluding demo).")
        return uids
    except Exception as e:
        print(f"💥 [DB_MANAGER] Error fetching Gmail-enabled family UIDs: {e}")
        return []

def save_gmail_token(uid: str, refresh_token: str) -> bool:
    """Save (or overwrite) the gmail_refresh_token for a family document."""
    print(f"\n🔐 [DB_MANAGER] Saving Gmail refresh token for UID: {uid}")
    if db is None:
        print("⚠️ [DB_MANAGER] Firestore not initialized.")
        return False
    try:
        db.collection("families").document(uid).update({"gmail_refresh_token": refresh_token})
        print(f"✅ [DB_MANAGER] Gmail token saved for {uid}.")
        _family_profile_cache.pop(uid, None) # invalidate explicitly
        return True
    except Exception as e:
        print(f"💥 [DB_MANAGER] Error saving Gmail token: {e}")
        return False

def update_family_field(uid: str, field: str, value) -> bool:
    """Update a single top-level field on a family document."""
    if db is None:
        return False
    try:
        db.collection("families").document(uid).update({field: value})
        _family_profile_cache.pop(uid, None) # invalidate explicitly
        return True
    except Exception as e:
        print(f"💥 [DB_MANAGER] Error updating field '{field}' for {uid}: {e}")
        return False

def has_gmail_token(uid: str) -> bool:
    """Return True if the family has a non-empty gmail_refresh_token."""
    if db is None:
        return False
    try:
        doc = db.collection("families").document(uid).get()
        if doc.exists:
            token = doc.to_dict().get("gmail_refresh_token", "")
            return bool(token)
        return False
    except Exception as e:
        print(f"💥 [DB_MANAGER] Error checking Gmail token for {uid}: {e}")
        return False

def save_processed_portfolio(uid: str, portfolio_data: dict):
    """
    Save the final processed portfolio JSON to the 'portfolios' collection.
    """
    print(f"\n💾 [DB_MANAGER] Saving processed portfolio for UID: {uid}...")
    if db is None:
        print("⚠️ [DB_MANAGER] Firestore not initialized (missing key). Skipping save.")
        return False
    try:
        doc_ref = db.collection("portfolios").document(uid)
        doc_ref.set(portfolio_data)
        # Invalidate cache so the next GET fetches from Firestore
        _processed_portfolio_cache.pop(uid, None)
        print(f"✅ [DB_MANAGER] Successfully saved and invalidated cache for {uid}")
        return True
    except Exception as e:
        print(f"💥 [DB_MANAGER] Error saving portfolio: {e}")
        return False


# ──────────────────────────────────────────────────────────────────────────────
# Market Data Cache  (Stale-While-Revalidate pattern)
# Collection: market_cache / Document ID: track_name
# ──────────────────────────────────────────────────────────────────────────────

def save_market_cache(track_name: str, data: list) -> bool:
    """
    Persist a list of top-competitor dicts to Firestore for a given track.

    Document path: market_cache/{track_name}
    Fields stored:
      - competitors  : the raw list of competitor dicts
      - last_updated : Firestore server timestamp

    Returns True on success, False otherwise.
    """
    print(f"\n💾 [DB_MANAGER] Saving market cache for track: '{track_name}'...")
    if db is None:
        print("⚠️ [DB_MANAGER] Firestore not initialized. Skipping market cache save.")
        return False
    try:
        doc_ref = db.collection("market_cache").document(track_name)
        doc_ref.set({
            "competitors": data,
            "last_updated": firestore.SERVER_TIMESTAMP,
        })
        print(f"✅ [DB_MANAGER] Market cache saved for track '{track_name}' ({len(data)} competitors).")
        return True
    except Exception as e:
        print(f"💥 [DB_MANAGER] Error saving market cache for '{track_name}': {e}")
        return False


import datetime

def get_market_cache(track_name: str):
    """
    Retrieve the cached competitor list from Firestore for a given track.

    Returns:
      list  – the cached competitors list if found.
      None  – if the document does not exist or Firestore is unavailable.
    """
    print(f"\n🔍 [DB_MANAGER] Fetching market cache for track: '{track_name}'...")
    if db is None:
        print("⚠️ [DB_MANAGER] Firestore not initialized. Skipping market cache fetch.")
        return None
    try:
        doc_ref = db.collection("market_cache").document(track_name)
        doc = doc_ref.get()
        if doc.exists:
            data = doc.to_dict()
            last_updated = data.get("last_updated")
            if last_updated:
                # Firestore timestamp comes back as an aware datetime object
                now = datetime.datetime.now(datetime.timezone.utc)
                try:
                    if (now - last_updated).days > 30:
                        print(f"ℹ️ [DB_MANAGER] Market cache STALE (>30 days) for '{track_name}'.")
                        return None
                except Exception as ex:
                    print(f"⚠️ [DB_MANAGER] Error comparing dates: {ex}")
                    
            cached = data.get("competitors")
            print(f"✅ [DB_MANAGER] Market cache HIT for '{track_name}' ({len(cached or [])} competitors).")
            return cached
        print(f"ℹ️ [DB_MANAGER] Market cache MISS for '{track_name}' – no document found.")
        return None
    except Exception as e:
        print(f"💥 [DB_MANAGER] Error reading market cache for '{track_name}': {e}")
        return None

# ──────────────────────────────────────────────────────────────────────────────
# FX Rate Global Cache
# Collection: config / Document ID: fx_rates
# ──────────────────────────────────────────────────────────────────────────────

def save_fx_rate(rate: float, date_str: str) -> bool:
    """Save the global USD/ILS exchange rate to Firestore."""
    if db is None:
        return False
    try:
        doc_ref = db.collection("config").document("fx_rates")
        doc_ref.set({
            "usd_ils": {
                "rate": rate,
                "date": date_str,
                "fetched_at": firestore.SERVER_TIMESTAMP
            }
        }, merge=True)
        return True
    except Exception as e:
        print(f"💥 [DB_MANAGER] Error saving FX rate: {e}")
        return False

def get_fx_rate() -> dict | None:
    """Get the global USD/ILS exchange rate from Firestore."""
    if db is None:
        return None
    try:
        doc_ref = db.collection("config").document("fx_rates")
        doc = doc_ref.get()
        if doc.exists:
            data = doc.to_dict().get("usd_ils", {})
            # check the timestamp
            fetched_at = data.get("fetched_at")
            if fetched_at:
                now = datetime.datetime.now(datetime.timezone.utc)
                diff_hours = (now - fetched_at).total_seconds() / 3600
                if diff_hours < 12:
                    return data
            print(f"ℹ️ [DB_MANAGER] FX rate cache STALE or missing.")
        return None
    except Exception as e:
        print(f"💥 [DB_MANAGER] Error getting FX rate: {e}")
        return None


# ──────────────────────────────────────────────────────────────────────────────
# Portfolio Snapshots  (monthly granularity)
# Collection: portfolios/{uid}/snapshots/{YYYY-MM}
# ──────────────────────────────────────────────────────────────────────────────

def save_portfolio_snapshot(uid: str, total_value_ils: float) -> bool:
    """
    Save a **monthly** snapshot of portfolio total value (ILS) for the chart.
    Document ID is the current month (YYYY-MM).  Each update overwrites the
    existing document for this month, so only the latest run per month is kept.
    This keeps storage minimal: at most 12 documents per year per user.
    """
    if db is None:
        return False
    try:
        month_key = datetime.datetime.now().strftime("%Y-%m")
        doc_ref = (
            db.collection("portfolios")
            .document(uid)
            .collection("snapshots")
            .document(month_key)
        )
        doc_ref.set({
            "month": month_key,
            "total_value_ils": total_value_ils,
            "timestamp": firestore.SERVER_TIMESTAMP,
        })
        print(f"📸 [DB_MANAGER] Monthly snapshot saved for {uid} ({month_key}): ₪{total_value_ils:,.0f}")
        return True
    except Exception as e:
        print(f"💥 [DB_MANAGER] Error saving portfolio snapshot for {uid}: {e}")
        return False


def get_portfolio_snapshots(uid: str, from_month: str | None = None) -> list:
    """
    Return monthly snapshots sorted by month ascending.

    Args:
        uid:        Family UID.
        from_month: Inclusive lower bound in 'YYYY-MM' format.
                    Defaults to the start of the current year (YYYY-01).

    Each item: { "month": "YYYY-MM", "total_value_ils": float }
    """
    if db is None:
        return []
    try:
        if from_month is None:
            from_month = f"{datetime.datetime.now().year}-01"
        docs = (
            db.collection("portfolios")
            .document(uid)
            .collection("snapshots")
            .where("month", ">=", from_month)
            .order_by("month")
            .stream()
        )
        result = []
        for d in docs:
            data = d.to_dict()
            result.append({
                "month": data.get("month", d.id),
                "total_value_ils": data.get("total_value_ils", 0.0),
            })
        print(f"📊 [DB_MANAGER] Loaded {len(result)} snapshots for {uid} (from {from_month})")
        return result
    except Exception as e:
        print(f"💥 [DB_MANAGER] Error fetching snapshots for {uid}: {e}")
        return []


def save_portfolio_deposit(uid: str, amount_ils: float, date_str: str) -> bool:
    """
    Record a cash deposit (new money added to the portfolio).
    Stored as individual records so the return calculation can subtract
    deposits and avoid inflating the performance figure.

    Document path: portfolios/{uid}/deposits/{auto_id}
    """
    if db is None:
        return False
    try:
        _, doc_ref = (
            db.collection("portfolios")
            .document(uid)
            .collection("deposits")
            .add({
                "date": date_str,
                "month": date_str[:7],  # "YYYY-MM" for easy range queries
                "amount_ils": amount_ils,
                "recorded_at": firestore.SERVER_TIMESTAMP,
            })
        )
        print(f"💰 [DB_MANAGER] Deposit recorded for {uid}: ₪{amount_ils:,.0f} on {date_str} (doc: {doc_ref.id})")
        return True
    except Exception as e:
        print(f"💥 [DB_MANAGER] Error saving deposit for {uid}: {e}")
        return False


def get_portfolio_deposits(uid: str, from_month: str | None = None) -> list:
    """
    Return deposit records sorted by date ascending.

    Args:
        uid:        Family UID.
        from_month: Inclusive lower bound in 'YYYY-MM' format.
                    Defaults to the start of the current year.

    Each item: { "date": "YYYY-MM-DD", "month": "YYYY-MM", "amount_ils": float }
    """
    if db is None:
        return []
    try:
        if from_month is None:
            from_month = f"{datetime.datetime.now().year}-01"
        docs = (
            db.collection("portfolios")
            .document(uid)
            .collection("deposits")
            .where("month", ">=", from_month)
            .order_by("month")
            .stream()
        )
        result = []
        for d in docs:
            data = d.to_dict()
            result.append({
                "date": data.get("date", ""),
                "month": data.get("month", data.get("date", "")[:7]),
                "amount_ils": data.get("amount_ils", 0.0),
            })
        print(f"💰 [DB_MANAGER] Loaded {len(result)} deposits for {uid} (from {from_month})")
        return result
    except Exception as e:
        print(f"💥 [DB_MANAGER] Error fetching deposits for {uid}: {e}")
        return []


# ──────────────────────────────────────────────────────────────────────────────
# Cron Helpers: Portfolios and Holdings
# ──────────────────────────────────────────────────────────────────────────────

def get_all_family_uids_for_holdings() -> list:
    """Return a list of all family UIDs in Firestore to iterate through."""
    if db is None:
        return []
    try:
        # We use select(['__name__']) to only fetch document IDs to save bandwidth
        docs = db.collection("families").select(['__name__']).stream()
        return [doc.id for doc in docs if not config.is_demo_uid(doc.id)]
    except Exception as e:
        print(f"💥 [DB_MANAGER] Error fetching all family UIDs: {e}")
        return []

def get_family_holdings(uid: str) -> list:
    """Fetch all documents in the family's 'holdings' subcollection."""
    if db is None:
        return []
    try:
        docs = db.collection("families").document(uid).collection("holdings").stream()
        return [doc.to_dict() | {"id": doc.id} for doc in docs]
    except Exception as e:
        print(f"💥 [DB_MANAGER] Error fetching holdings for {uid}: {e}")
        return []

def update_family_holding(uid: str, ticker: str, data: dict) -> bool:
    """Update fields for a specific holding in the family's 'holdings' subcollection."""
    if db is None:
        return False
    try:
        db.collection("families").document(uid).collection("holdings").document(ticker).set(data, merge=True)
        return True
    except Exception as e:
        print(f"💥 [DB_MANAGER] Error updating holding {ticker} for {uid}: {e}")
        return False

def update_portfolio_summary(uid: str, total_value: float, daily_return: float, total_return: float) -> bool:
    """Save the calculated aggregate stats back to families/{uid} under stock_portfolio_summary."""
    if db is None:
        return False
    try:
        summary_data = {
            "total_value": total_value,
            "daily_return": daily_return,
            "total_return": total_return,
            "last_updated": firestore.SERVER_TIMESTAMP
        }
        db.collection("families").document(uid).update({"stock_portfolio_summary": summary_data})
        return True
    except Exception as e:
        print(f"💥 [DB_MANAGER] Error updating portfolio summary for {uid}: {e}")
        return False

# ==========================================
# Chat History Management (Firestore)
# Note: Manually configure TTL on the `createdAt` field in the Google Cloud Console for 30 days!
# ==========================================

def save_chat_message(uid: str, role: str, text: str) -> bool:
    """Saves a single chat message to the families/{uid}/chat_history subcollection."""
    if db is None:
        return False
    try:
        from datetime import datetime, timedelta, timezone
        now = datetime.now(timezone.utc)
        expiration_time = now + timedelta(days=30)
        
        doc_ref = db.collection("families").document(uid).collection("chat_history").document()
        doc_ref.set({
            "role": role,
            "text": text,
            "createdAt": firestore.SERVER_TIMESTAMP,
            "expireAt": expiration_time,
            "timestamp": now.isoformat()
        })
        return True
    except Exception as e:
        print(f"💥 [DB_MANAGER] Error saving chat message for {uid}: {e}")
        return False

def get_chat_history(uid: str, limit: int = 50) -> list:
    """Retrieves the last `limit` messages from chat_history ordered by createdAt asc."""
    if db is None:
        return []
    try:
        docs = db.collection("families").document(uid).collection("chat_history") \
            .order_by("createdAt", direction=firestore.Query.DESCENDING) \
            .limit(limit).stream()
        
        # We queried descending to get the newest, but we want to return them in chronological order
        msgs = [d.to_dict() for d in docs]
        return msgs[::-1]  # reverse
    except Exception as e:
        # If the index doesn't exist yet, this will throw an error. We fallback to fetching without order
        print(f"⚠️ [DB_MANAGER] Error fetching chat history for {uid} (index missing?): {e}")
        try:
             docs = db.collection("families").document(uid).collection("chat_history").stream()
             msgs = [d.to_dict() for d in docs]
             msgs.sort(key=lambda x: x.get("timestamp", ""))
             return msgs[-limit:]
        except Exception as inner_e:
             print(f"💥 [DB_MANAGER] Fallback fetching failed: {inner_e}")
             return []


# ==========================================
# Alternative Investments (Firestore)
# ==========================================

def add_alt_project(uid: str, project_data: dict) -> str | None:
    """Add a new alternative investment project to the family's alt_projects subcollection."""
    if db is None:
        return None
    try:
        if 'id' in project_data and project_data['id']:
            doc_ref = db.collection("families").document(uid).collection("alt_projects").document(project_data['id'])
            doc_ref.set(project_data)
        else:
            _, doc_ref = db.collection("families").document(uid).collection("alt_projects").add(project_data)
        return doc_ref.id
    except Exception as e:
        print(f"💥 [DB_MANAGER] Error adding alt project for {uid}: {e}")
        return None

def get_alt_projects(uid: str) -> list:
    """Fetch all alternative investment projects for the family."""
    if db is None:
        return []
    try:
        docs = db.collection("families").document(uid).collection("alt_projects").stream()
        return [doc.to_dict() | {"id": doc.id} for doc in docs]
    except Exception as e:
        print(f"💥 [DB_MANAGER] Error fetching alt projects for {uid}: {e}")
        return []

def add_leveraged_policy(uid: str, policy_data: dict) -> str | None:
    """Add a new leveraged policy to the family's leveraged_policies subcollection."""
    if db is None:
        return None
    try:
        if 'id' in policy_data and policy_data['id']:
            doc_ref = db.collection("families").document(uid).collection("leveraged_policies").document(policy_data['id'])
            doc_ref.set(policy_data)
        else:
            _, doc_ref = db.collection("families").document(uid).collection("leveraged_policies").add(policy_data)
        return doc_ref.id
    except Exception as e:
        print(f"💥 [DB_MANAGER] Error adding leveraged policy for {uid}: {e}")
        return None

def get_leveraged_policies(uid: str) -> list:
    """Fetch all leveraged policies for the family."""
    if db is None:
        return []
    try:
        docs = db.collection("families").document(uid).collection("leveraged_policies").stream()
        return [doc.to_dict() | {"id": doc.id} for doc in docs]
    except Exception as e:
        print(f"💥 [DB_MANAGER] Error fetching leveraged policies for {uid}: {e}")
        return []

# ──────────────────────────────────────────────────────────────────────────────
# Israeli Prime Rate Cache
# Collection: settings / Document ID: financials
# ──────────────────────────────────────────────────────────────────────────────

def save_prime_rate(rate: float) -> bool:
    """Save the current Israeli Prime Rate to Firestore under settings/financials."""
    if db is None:
        return False
    try:
        doc_ref = db.collection("settings").document("financials")
        doc_ref.set({
            "current_prime_rate": rate,
            "last_updated": firestore.SERVER_TIMESTAMP
        }, merge=True)
        print(f"✅ [DB_MANAGER] Israeli Prime Rate saved: {rate}%")
        return True
    except Exception as e:
        print(f"💥 [DB_MANAGER] Error saving prime rate: {e}")
        return False

def get_prime_rate() -> float | None:
    """Get the current Israeli Prime Rate from Firestore."""
    if db is None:
        return None
    try:
        doc_ref = db.collection("settings").document("financials")
        doc = doc_ref.get()
        if doc.exists:
            return doc.to_dict().get("current_prime_rate")
        return None
    except Exception as e:
        print(f"💥 [DB_MANAGER] Error fetching prime rate: {e}")
        return None


def get_sent_13f_alert_keys() -> set[str]:
    """Return the set of 13F alert keys already sent.

    Reads settings/agent_state from Firestore.
    Each key has format: "{guru_name}:{ticker}:{quarter}"
    e.g. "Berkshire Hathaway:AAPL:Q4 2024"

    Returns an empty set if the document doesn't exist or on any error.
    """
    if db is None:
        return set()
    try:
        doc_ref = db.collection("settings").document("agent_state")
        doc = doc_ref.get()
        if doc.exists:
            return set(doc.to_dict().get("sent_alerts", {}).keys())
        return set()
    except Exception as e:
        print(f"💥 [DB_MANAGER] Error fetching sent 13F alert keys: {e}")
        return set()


def mark_13f_alert_sent(alert_key: str) -> bool:
    """Mark a 13F alert as sent in Firestore to prevent future duplicates.

    Writes to settings/agent_state using update() with dot-notation so that
    only the specific key is added without overwriting other sent alerts.

    Args:
        alert_key: Format "{guru_name}:{ticker}:{quarter}"
                   e.g. "Berkshire Hathaway:AAPL:Q4 2024"

    Returns:
        True on success, False on failure.
    """
    if db is None:
        return False
    try:
        doc_ref = db.collection("settings").document("agent_state")
        # Use update() with dot-notation to set a nested field without
        # overwriting sibling keys in sent_alerts.
        doc_ref.set(
            {"sent_alerts": {alert_key: True}},
            merge=True
        )
        print(f"✅ [DB_MANAGER] Marked 13F alert as sent: {alert_key}")
        return True
    except Exception as e:
        print(f"💥 [DB_MANAGER] Error marking 13F alert sent '{alert_key}': {e}")
        return False


def save_policy_chunks(uid: str, policy_id: str, chunks: list) -> bool:
    """Delete existing chunks for policy_id then write new ones.

    Args:
        uid:       Family UID (Firestore document ID under "families").
        policy_id: Stable slug identifying the policy (used for dedup).
        chunks:    List of chunk dicts with keys: chunk_id, text, anchor,
                   embedding, policy_id, source_doc.

    Returns:
        True on success, False when db is unavailable or an error occurs.
    """
    if db is None:
        return False
    try:
        subcol = (
            db.collection("families")
            .document(uid)
            .collection("insurance_chunks")
        )
        # Delete stale chunks for this policy before writing fresh ones.
        for old in subcol.where("policy_id", "==", policy_id).stream():
            old.reference.delete()
        # Write each chunk; chunk_id is the document ID, not a field.
        for chunk in chunks:
            payload = {k: v for k, v in chunk.items() if k != "chunk_id"}
            subcol.document(chunk["chunk_id"]).set(payload)
        return True
    except Exception as e:
        print(f"💥 [DB_MANAGER] Error saving policy chunks for uid={uid} policy={policy_id}: {e}")
        return False


def get_insurance_chunks(uid: str) -> list:
    """Return all insurance chunk dicts for a family.

    Args:
        uid: Family UID.

    Returns:
        List of dicts (one per chunk document), empty list on error or no db.
    """
    if db is None:
        return []
    try:
        subcol = (
            db.collection("families")
            .document(uid)
            .collection("insurance_chunks")
        )
        return [doc.to_dict() for doc in subcol.stream()]
    except Exception as e:
        print(f"💥 [DB_MANAGER] Error fetching insurance chunks for uid={uid}: {e}")
        return []
