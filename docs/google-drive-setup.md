# Google Drive API Setup (Service Account)

This project reads transcribed text, audio, and video files directly from Google Drive using the **Google Drive API v3** with a **Google Cloud Service Account**.

Using a Service Account provides:
- **Read-only, least-privilege access** scoped strictly to the shared Google Drive folder(s).
- **Non-expiring credentials** suitable for headless Docker containers.
- **Separation of concerns**: end-user authentication for the Web UI is completely independent of Google Drive access.

> **Cost note:** Enabling the Google Drive API and using a Service Account is free. No billing account or credit card is required.

---

## 1. Create a Google Cloud Project

1. Open the [Google Cloud Console](https://console.cloud.google.com/).
2. Click the project selector dropdown in the top navigation bar and choose **New Project**.
3. Enter a project name (e.g., `searchable-transcribes`), leave Organization/Location as default, and click **Create**.
4. Ensure the newly created project is selected in the top bar.

---

## 2. Enable the Google Drive API

1. In the left navigation menu, go to **APIs & Services → Library** (or search for `Google Drive API` in the top search bar).
2. Click **Google Drive API**.
3. Click **Enable**.

---

## 3. Create a Service Account

1. Go to **IAM & Admin → Service Accounts**.
2. Click **+ Create Service Account**.
3. Fill in the details:
   - **Service account name:** `transcribes-reader` (or any descriptive name)
   - **Service account ID:** auto-generated (e.g., `transcribes-reader@<project-id>.iam.gserviceaccount.com`)
   - **Description:** `Read-only access to Google Drive transcripts and media`
4. Click **Create and Continue**.
5. **Grant this service account access to project (Optional):** Skip this step—no GCP project IAM roles are needed. Access to Drive files is controlled purely via Google Drive folder sharing. Click **Continue**.
6. **Grant users access to this service account (Optional):** Skip and click **Done**.

---

## 4. Generate and Download the JSON Key

1. In the **Service Accounts** list, click on the email address of the service account you just created.
2. Open the **Keys** tab.
3. Click **Add Key → Create new key**.
4. Select **JSON** and click **Create**.
5. Your browser will download a `.json` credentials file.

> **Troubleshooting (Workspace organizations):** If your Google Cloud project belongs to a Google Workspace organization with `iam.disableServiceAccountKeyCreation` enforced, key creation may be blocked. In that case, create the project under a personal Google account or have your Workspace admin allow key creation for this project.

---

## 5. Save the Key Locally

Move the downloaded JSON key into the project's `secrets/` directory (which is excluded from Git via `.gitignore`):

```bash
mkdir -p secrets
mv ~/Downloads/<downloaded-key-file>.json secrets/gdrive-service-account.json
chmod 600 secrets/gdrive-service-account.json
```

---

## 6. Share the Google Drive Folder with the Service Account

1. Copy the service account's email address (found in the GCP Console or in `secrets/gdrive-service-account.json` under the `"client_email"` field, e.g., `transcribes-reader@<project-id>.iam.gserviceaccount.com`).
2. Open [Google Drive](https://drive.google.com/) and locate the root folder containing the transcripts, audio, and video files.
3. Right-click the folder → **Share → Share**.
4. Paste the service account's email address.
5. Set the permission to **Viewer** (read-only).
6. Uncheck **Notify people** (service accounts do not have an email inbox) and click **Share**.

> **Shared Drives note:** If the folder resides in a Google Workspace **Shared Drive**, add the service account as a **Viewer** on the folder (or on the Shared Drive itself if folder-level sharing is restricted). Our API client uses `supportsAllDrives=True` and `includeItemsFromAllDrives=True` to support both My Drive and Shared Drives.

---

## 7. Copy the Root Folder ID

1. Open the shared folder in Google Drive.
2. Copy the folder ID from the URL in your browser's address bar:
   ```text
   https://drive.google.com/drive/folders/<FOLDER_ID>
   ```
   *(Ignore any trailing query string such as `?usp=sharing`.)*

---

## Security & Docker Deployment Notes

- **Never commit credentials:** `secrets/` and `.env` are ignored in `.gitignore`.
- **Read-only scope:** Application code should request only the `https://www.googleapis.com/auth/drive.readonly` OAuth scope in addition to Viewer-only Drive sharing.
- **Docker containers:** Do **not** `COPY` the JSON key into a Docker image. Mount it at runtime as a read-only volume or secret, e.g.:
  ```bash
  docker run -v ./secrets/gdrive-service-account.json:/run/secrets/gdrive-service-account.json:ro \
    -e GDRIVE_CREDENTIALS_FILE=/run/secrets/gdrive-service-account.json \
    -e GDRIVE_ROOT_FOLDER_ID=<FOLDER_ID> \
    ...
  ```
- **Revoking or rotating access:** Remove the service account email from the Drive folder's sharing list, or delete the key under **IAM & Admin → Service Accounts → Keys** in Google Cloud Console.
