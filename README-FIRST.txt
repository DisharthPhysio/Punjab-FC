Punjab FC - Play Store preparation (do NOT upload this file to GitHub)

HOW TO USE
1. Unzip this on your computer. You will see two folders: backend and frontend (plus memory and test_reports).
2. Go to https://github.com/DisharthPhysio/Punjab-FC  ->  "Add file"  ->  "Upload files".
3. Drag the folders from this zip into the page, then click "Commit changes" (keep "Commit directly to the main branch").
   Every file here replaces the old one at the same path. Nothing is deleted.
4. Render redeploys both services by itself (about 5 minutes). Wait until both show "Live".

WHAT IT CONTAINS
- SECURITY FIX (important): the hidden super-admin login can no longer be opened with the password that was visible in
  the public repository. See step 0 in the guide.
- Delete my account: in the app and on a public web page (Google Play requires this).
- Complete deletion: removing a player now also removes their check-ins, GPS data and notes.
- Neutral app description in the web manifest, privacy policy updated, credentials removed from docs/tests.
