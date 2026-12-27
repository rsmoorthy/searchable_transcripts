# Google Sign-In (OAuth 2.0) Setup

This application uses **Google Sign-In only** (no passwords) for end-user authentication. You can create the OAuth 2.0 Web Client in the **same Google Cloud Project** you created for the Google Drive Service Account.

> **Access control note:** Signing in with Google only proves identity. Any Google user who does **not** have a role (`admin`, `curator`, or `reader`) assigned in the app will see only a **"Restricted Access"** page and cannot view transcripts or media.

---

## 1. Configure the OAuth Consent Screen

1. Open [Google Cloud Console](https://console.cloud.google.com/) and select your project (e.g., `searchable-transcribes`).
2. Go to **Google Auth Platform → Branding / Overview** (or **APIs & Services → OAuth consent screen**).
3. Click **Get Started** (if not configured yet):
   - **App name:** `MaunaYogam Searchable Transcripts` (or your preferred name)
   - **User support email:** your email
   - **Audience:** Choose **External** (unless all users belong to one Google Workspace org, in which case **Internal** is simpler).
   - **Contact information:** your email
4. Under **Data Access / Scopes**, only standard OpenID scopes are needed:
   - `openid`
   - `email` (`userinfo.email`)
   - `profile` (`userinfo.profile`)
   *(These are non-sensitive scopes—no Google app verification is required even when published!)*
5. Under **Audience**:
   - While testing, you can leave Publishing Status as **Testing** and add tester emails under **Test users**, **OR** click **Publish App** immediately so any invited user (whom you assign a role in the app) can sign in without maintaining a separate Google Cloud test-user list.

---

## 2. Create the OAuth 2.0 Web Client

1. Go to **Google Auth Platform → Clients** (or **APIs & Services → Credentials → + Create Credentials → OAuth client ID**).
2. **Application type:** `Web application`
3. **Name:** `Searchable Transcripts Web`
4. **Authorized JavaScript origins:**
   - Local dev: `http://localhost:8000`
   - Production (later): `https://your-domain.example.com`
5. **Authorized redirect URIs:**
   - Local dev: `http://localhost:8000/auth/callback`
   - Production (later): `https://your-domain.example.com/auth/callback`
6. Click **Create**.
7. Copy the **Client ID** and **Client Secret**.

---

## 3. Configure Environment Variables

Add these values to your `.env` file (copied from `.env.example`, never committed to Git):

```env
APP_BASE_URL=http://localhost:8000
SESSION_SECRET=<generate-with: python3 -c "import secrets; print(secrets.token_hex(32))">
GOOGLE_OAUTH_CLIENT_ID=<your-client-id>.apps.googleusercontent.com
GOOGLE_OAUTH_CLIENT_SECRET=<your-client-secret>
BOOTSTRAP_ADMIN_EMAILS=your-email@gmail.com
```

### Bootstrap Admin
Any email listed in `BOOTSTRAP_ADMIN_EMAILS` (comma-separated, case-insensitive) is automatically granted the **`admin`** role upon first sign-in. From the Admin panel inside the app, you can then add/assign `admin`, `curator`, or `reader` roles to other users.
