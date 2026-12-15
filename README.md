# Daily Cybersecurity Digest (free, cloud-only)

GitHub Actions pipeline: RSS news -> dedupe/verify/rank -> Gemini English scripts (source fact-checked) ->
edge-tts voices -> animated HTML scenes -> ffmpeg MP4 -> YouTube private upload with `publishAt` 06:00 IST.
Produces **one English video per day**. Tamil translation, Tamil video generation and Telegram notifications have been removed. Gmail is the only notification channel.

## Setup checklist
1. **GitHub**: create a repo, upload this folder's contents. A private repo gets 2,000 free Actions minutes/month;
   a daily English render needs roughly 600-800, so watch usage (a public repo has unlimited minutes but never
   commit secrets).
2. **Secrets** (Settings -> Secrets and variables -> Actions):
   `GEMINI_API_KEY` (aistudio.google.com), `YT_CLIENT_ID`, `YT_CLIENT_SECRET`, `YT_REFRESH_TOKEN`,
   `MAIL_USERNAME` (Gmail address), `MAIL_PASSWORD` (Google App Password). Optional: `MAIL_TO` (recipient; defaults
   to `MAIL_USERNAME`), `GROQ_API_KEY` (LLM fallback), `GOOGLE_TTS_API_KEY`
   (TTS fallback if edge-tts is blocked on runners), `NVD_API_KEY` (faster CVE lookups).
3. **Google Cloud / YouTube**: new project -> enable *YouTube Data API v3* -> OAuth consent screen (External) ->
   **publish to "In production"** (otherwise the refresh token expires in 7 days) -> create a *Desktop app* OAuth
   client -> download `client_secret.json`. Keep this file local; it is ignored by Git and must never be committed.
4. **Authorize your existing channel once, locally**:
   `pip install google-auth-oauthlib` then `python -m src.youtube.auth_local client_secret.json`.
   Copy the three printed values into the Secrets.
5. **API audit**: uploads from unaudited API projects are locked private. Submit the YouTube API Services audit
   form early (it can take weeks). Until approved, the videos upload but you must publish manually.
6. **Optional**: add royalty-free background music as `assets/music.mp3`.
7. Review `config/feeds.yaml` (some feed URLs, e.g. CERT-In, may need updating) and `config/settings.yaml`.

## Testing
Actions -> *Daily Cybersecurity Digest* -> **Run workflow** with `dry_run = true`. Download the artifact and check:
- `out/<date>/run.log`: accepted/rejected stories, fact-check issues, narration length.
- `en/` MP4: audio sync, English subtitles and slides, 15-20 minute length.
- `metadata.json`: title, description (sources + timestamps), tags.
Repeat 3-5 days. Then run once with `dry_run = false`, confirm the private video shows the scheduled time in
YouTube Studio, then leave the cron on.

## Behaviour and safeguards
- New stories are deduplicated against published URLs/CVEs. Previously published stories are monitored for 30 days;
  recent related feed items are matched by URL, shared CVE or strong title similarity, then Gemini screens for a
  material development. Accepted follow-ups pass through the existing source-grounded script fact-check and are
  included in the next day's digest; previous YouTube videos are never edited.
- Follow-up monitoring is limited by the configured RSS feeds and their update metadata. A missing RSS update or
  a story reported with no recognizable URL/CVE/title overlap may not be detected.
- Story rejected (fail closed) if the LLM fact-check fails, a CVE ID is not found in NVD/source. If fewer than `min_stories` pass, no video is made and the workflow failure email is sent.
- Gmail daily reports are sent after successful pipeline completion. GitHub Actions sends a failure email for failed
  runs, including validation, rendering and YouTube upload failures. Configure Gmail with a Google App Password.
- Quality gate: if duration/size checks fail, the video uploads **private and unscheduled** and you are alerted.
- Uploads set `containsSyntheticMedia=true`; descriptions credit sources with publication dates.
- `state/published.json` is committed each run (dedupe memory, and it prevents GitHub from disabling the schedule
  after 60 days of inactivity).

## Known limits / things to watch
- edge-tts is unofficial and may be throttled on cloud IPs -> set `GOOGLE_TTS_API_KEY` fallback.
- Scenes animate for ~2.5 s then hold while the narration continues (keeps render time within free limits).
- Free-tier LLM limits and model names change; update `llm.model` in `config/settings.yaml` if needed.
- Quota: an upload with thumbnail and captions costs ~2,000 of 10,000 daily units (two videos = ~4,100).

## Weekly Threat Actor Report (separate track)
A second, independent pipeline that produces **one English video per week** on the behaviour of the most active
threat actors. Workflow: `.github/workflows/weekly.yml` (Sundays 09:00 IST, video scheduled for 18:00 IST;
**Run workflow** with `dry_run = true` to test). Code: `src/weekly_main.py`, `src/news/actor_gather.py`,
`src/ai/actor_scripts.py`. Settings: the `weekly:` block in `config/settings.yaml`.

- ChatGPT web search finds reporting from the last 7 days that names an actor (campaigns, changed tactics or
  tooling, targeting shifts, ransomware group activity, law-enforcement action). Invented links are dropped.
- Names and aliases stated by the sources are merged. Actors are ranked by the number of independent outlets that
  reported on them; the top `max_actors` (default 5) go in the video.
- Each linked article is opened. Per actor, four scenes are written (who they are, what they did this week, how they
  operate, how to defend) from the article text only, then fact-checked against it by a second model. Attribution
  and confidence wording must match the sources; unsupported claims reject the actor (fail closed).
- Fewer than `min_actors` verified actors -> no video and a warning email. Same quality gate, Gmail reports and
  private-until-reviewed behaviour as the daily digest. No podcast episode is published for the weekly video.
- Dedupe memory is `state/weekly.json` (committed by the workflow). It is independent of `state/published.json`,
  so the daily digest is unaffected. The weekly track does not use the Cloud Run state bucket.
- There is no RSS fallback: if OpenAI search is unavailable the run fails with an email alert.
- Local run: `python -m src.weekly_main --dry-run`.

## Running on Google Cloud (Cloud Run Job + Cloud Scheduler)
Runs the same pipeline in a container. Dedupe state lives in a Cloud Storage bucket instead of git.
Groq is still an external API and is used only when all Gemini models fail.

1. Create or pick a GCP project, enable billing, and install and log in to the `gcloud` CLI.
2. Get the YouTube OAuth values as in step 3-4 above (`client_secret.json` stays on your machine, never in the image).
3. Set the environment variables listed at the top of `deploy/setup_gcp.sh`, then run:
   `PROJECT=your-project-id bash deploy/setup_gcp.sh`
4. Test with `gcloud run jobs execute cyber-digest --region asia-south1 --args=--dry-run --wait`.
5. Turn off the GitHub Actions schedule (Actions -> workflow -> Disable) so the video isn't uploaded twice.

Notes:
- The job runs with `--max-retries 0`. A retry after a partial upload could publish a duplicate video.
- If a run fails, the Gmail alert includes the traceback and `run.log`.
- Failures also appear in Cloud Logging and in the Cloud Run Jobs execution list.
- If the job runs out of memory, raise `--memory` (for example 12Gi) in `deploy/setup_gcp.sh`.
