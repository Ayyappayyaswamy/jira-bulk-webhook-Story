print("✅ Python script started successfully")

#!/usr/bin/env python3
from flask import Flask, request, jsonify
import threading, os, logging, tempfile
from dotenv import load_dotenv
import requests, pandas as pd
from requests.auth import HTTPBasicAuth

# Load environment variables
load_dotenv()

app = Flask(__name__)

# Jira configuration
JIRA_DOMAIN = os.getenv("JIRA_DOMAIN")
JIRA_EMAIL = os.getenv("JIRA_EMAIL")
JIRA_API_TOKEN = os.getenv("JIRA_API_TOKEN")
DEFAULT_TRANSITION_ID = os.getenv("DEFAULT_TRANSITION_ID")
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET")  # optional for security

auth = HTTPBasicAuth(JIRA_EMAIL, JIRA_API_TOKEN)
HEADERS = {"Accept": "application/json", "Content-Type": "application/json"}

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

# ------------------ Jira helper functions ------------------ #
def _adf_from_text(multiline_text: str):
    """Convert plain multi-line text into a minimal ADF document with paragraphs."""
    lines = (multiline_text or "").split("\n")
    content = []
    for line in lines:
        content.append({
            "type": "paragraph",
            "content": [{"type": "text", "text": line}]
        })
    return {"type": "doc", "version": 1, "content": content or [{"type": "paragraph"}]}


def jira_get(path, params=None):
    url = f"{JIRA_DOMAIN}{path}"
    try:
        r = requests.get(url, auth=auth, headers=HEADERS, params=params, timeout=60)
        r.raise_for_status()
        return r.json()
    except requests.HTTPError as e:
        logging.error(f"GET {url} failed: {r.status_code} {r.text}")
        raise

def jira_post(path, json=None):
    url = f"{JIRA_DOMAIN}{path}"
    try:
        r = requests.post(url, auth=auth, headers=HEADERS, json=json, timeout=60)
        r.raise_for_status()
        try:
            return r.json()
        except ValueError:
            return {}
    except requests.HTTPError:
        logging.error(f"POST {url} failed: {r.status_code} {r.text}")
        raise

def jira_put(path, json=None):
    url = f"{JIRA_DOMAIN}{path}"
    r = requests.put(url, auth=auth, headers=HEADERS, json=json, timeout=60)
    if r.status_code not in (200, 204):
        logging.error(f"PUT {url} failed: {r.status_code} {r.text}")
        raise Exception(f"PUT failed: {r.status_code} {r.text}")

# ------------------ Core functions ------------------ #

def download_attachment(issue_key):
    """Download the first Excel or CSV attachment from the issue."""
    data = jira_get(f"/rest/api/3/issue/{issue_key}?fields=attachment")
    attachments = data.get("fields", {}).get("attachment", [])
    if not attachments:
        raise Exception("No attachments found.")

    for att in attachments:
        name = att.get("filename", "")
        if name.lower().endswith((".xlsx", ".xls", ".csv")):
            url = att.get("content")
            logging.info(f"Downloading {name}...")
            r = requests.get(url, auth=auth)
            temp_dir = tempfile.gettempdir()
            local_path = os.path.join(temp_dir, f"{issue_key}_{name}")
            os.makedirs(os.path.dirname(local_path), exist_ok=True)
            with open(local_path, "wb") as f:
                f.write(r.content)
            return local_path

    raise Exception("No Excel/CSV file found among attachments.")

def add_comment(issue_key, text):
    body = {"body": _adf_from_text(text)}
    jira_post(f"/rest/api/3/issue/{issue_key}/comment", json=body)
    logging.info(f"Comment added to {issue_key}")

def transition_issue(issue_key):
    """Move issue to Done (optional)."""
    if not DEFAULT_TRANSITION_ID:
        return
    jira_post(f"/rest/api/3/issue/{issue_key}/transitions", json={"transition": {"id": str(DEFAULT_TRANSITION_ID)}})
    logging.info(f"Issue {issue_key} transitioned to Done.")

def lookup_account_id(identifier):
    """Convert email or username to Jira accountId."""
    if not identifier or pd.isna(identifier):
        return None
    try:
        users = jira_get("/rest/api/3/user/search", params={"query": identifier})
        if users:
            return users[0].get("accountId")
    except Exception as e:
        logging.warning(f"Lookup failed for {identifier}: {e}")
    return None

def process_csv_or_excel(issue_key, file_path):
    """Read CSV/XLSX, create Jira issues, and comment results."""
    logging.info(f"Reading file {file_path}")

    # Read CSV or Excel
    if file_path.lower().endswith(".csv"):
        df = pd.read_csv(file_path)
    else:
        df = pd.read_excel(file_path)

    df.columns = [c.strip() for c in df.columns]

    # Required columns check
    required_cols = {"Project key", "Summary"}
    if not required_cols.issubset(set(df.columns)):
        raise Exception(f"Missing required columns: {required_cols - set(df.columns)}")

    created_count = 0
    errors = 0
    created_keys = []
    error_details = []

    for idx, row in df.iterrows():
        try:
            project_key = str(row.get("Project key")).strip()
            summary = str(row.get("Summary")).strip()
            issue_type = str(row.get("issue type") or row.get("Issue Type") or "Task").strip()
            description = f"Created via bulk upload for project: {row.get('Project Name', '')}"

            payload = {
                "fields": {
                    "project": {"key": project_key},
                    "summary": summary,
                    "description": {
                        "type": "doc",
                        "version": 1,
                        "content": [
                            {
                                "type": "paragraph",
                                "content": [
                                    {"type": "text", "text": description or ""}
                                ]
                            }
                        ]
                    },
                    "issuetype": {"name": issue_type}
                }
            }

           

            # Assignee and Reporter (lookup to accountId)
            assignee = lookup_account_id(row.get("assignee"))
            reporter = lookup_account_id(row.get("reporter"))

            if assignee:
                payload["fields"]["assignee"] = {"id": assignee}
            if reporter:
                payload["fields"]["reporter"] = {"id": reporter}

            # Basic validation per row
            row_errors = []
            if not project_key or project_key.lower() == "nan":
                row_errors.append("Missing Project key")
            if not summary or summary.lower() == "nan":
                row_errors.append("Missing Summary")
            if row_errors:
                errors += 1
                error_details.append(f"Row {idx + 2}: " + "; ".join(row_errors))  # +2 for header + 1-based
                continue

            # Create issue
            r = requests.post(f"{JIRA_DOMAIN}/rest/api/3/issue", json=payload, auth=auth)
            if r.status_code in (200, 201):
                key = r.json().get("key")
                created_keys.append(key)
                created_count += 1
                logging.info(f"Created issue {key}")
            else:
                logging.warning(f"Failed to create issue: {r.status_code} {r.text}")
                errors += 1
                error_details.append(f"Row {idx + 2}: Create failed {r.status_code} - {r.text}")

        except Exception as e:
            logging.exception(f"Error processing row: {e}")
            errors += 1
            error_details.append(f"Row {idx + 2}: Exception - {e}")

    # Post results
    # Build detailed results comment
    details_text = ""
    if error_details:
        max_lines = 25
        shown = error_details[:max_lines]
        details_text = "\n\nError details (first " + str(len(shown)) + "/" + str(len(error_details)) + "):\n" + "\n".join(shown)

    comment = (
        f"✅ Bulk upload completed.\n"
        f"Issues created: {created_count}\n"
        f"Errors: {errors}\n"
        f"Created keys: {', '.join(created_keys)}" + details_text
    )
    try:
        add_comment(issue_key, comment)
    except Exception as e:
        logging.warning(f"Failed to add completion comment on {issue_key}: {e}")
    try:
        transition_issue(issue_key)
    except Exception as e:
        logging.warning(f"Failed to transition issue {issue_key}: {e}")

# ------------------ Background job ------------------ #

def handle_webhook(issue_key):
    try:
        file_path = download_attachment(issue_key)
        process_csv_or_excel(issue_key, file_path)
    except Exception as e:
        logging.exception(e)
        try:
            add_comment(issue_key, f"❌ Bulk upload failed: {e}")
        except Exception as inner:
            logging.warning(f"Also failed to add failure comment on {issue_key}: {inner}")

# ------------------ Webhook Endpoint ------------------ #

@app.route("/webhook", methods=["POST"])
def webhook():
    # Optional secret validation
    if WEBHOOK_SECRET:
        secret_header = request.headers.get("X-Webhook-Secret")
        if secret_header != WEBHOOK_SECRET:
            logging.warning("Invalid webhook secret.")
            return jsonify({"error": "Forbidden"}), 403

    data = request.get_json()
    if not data or "issue" not in data or "key" not in data["issue"]:
        return jsonify({"error": "Invalid payload"}), 400

    issue_key = data["issue"]["key"]
    logging.info(f"Webhook received for issue {issue_key}")
    threading.Thread(target=handle_webhook, args=(issue_key,)).start()
    return jsonify({"status": "Accepted", "issue": issue_key}), 202

# ------------------ Main ------------------ #

if __name__ == "__main__":
    print("🚀 Starting Flask server on port 5000...")
    app.run(host="0.0.0.0", port=5000)

