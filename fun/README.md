# Tailor — resume & cover-letter helper

Paste a job description, choose **resume** and/or **cover letter**, and generate tailored output from:

1. **Experience bank** (`data/experience_bank.yaml`) — roles, bullets, skills, and flag metadata (source of truth)
2. **Personal background** (`data/background.md`) — voice/context for cover letters
3. **LaTeX resume template** (`data/resume_template.tex`) — sb2nov-style; fill this structure; keep custom macros

The model may **select and rephrase** facts from those sources. It must **never invent** employers, titles, dates, or metrics.

Outputs: tailored **`.tex`**, compiled **PDF** (via Compose `tex` service), and cover-letter **Markdown**.

---

## Quick start (Docker Compose)

```bash
# 1. API key (or MOCK_LLM=1 for offline)
cp .env.example .env
# Edit .env — set OPENAI_API_KEY or ANTHROPIC_API_KEY, or MOCK_LLM=1

# 2. Build & run both services (app + tex)
docker compose up --build

# 3. Open
# http://localhost:8000
```

Paste a JD and generate. The results panel **defaults to an embedded PDF preview** (rendered with PDF.js so it works in Cursor’s Simple Browser, not only Chrome’s native PDF iframe). Toggle to **LaTeX source** (editable) and use **Save & recompile PDF** after tweaks. **Download PDF** / **Open PDF** / **Download .tex** stay available. Files land under `data/output/` (`resume-*.tex`, `resume-*.pdf`, `cover-letter-*.md`).

This local prototype is not ready for public multi-user use: it uses one shared
experience bank and output directory. Keep it private until user data is separated
and deployment/privacy requirements are addressed.

**Pull / rebuild after updates:**

```bash
git pull
docker compose up --build
```

Stop with `Ctrl+C`, or `docker compose down`.

---

## PDF compile (Compose `tex` service)

| Piece | Role |
|-------|------|
| `app` | FastAPI UI; writes `.tex` into the shared `./data` mount; asks `tex` to compile |
| `tex` | TeX Live + `latexmk` sidecar (`Dockerfile.tex`); HTTP compile API on port **8080** |
| `./data` bind mount | Shared by both services — `app` sees `/app/data`, `tex` sees `/data` |

Flow: generate resume → save `data/output/resume-….tex` → `app` POSTs to `TEX_COMPILE_URL` → `latexmk -pdf` → `data/output/resume-….pdf`.

`TEX_COMPILE_URL` defaults to `http://host.docker.internal:8080/compile` (Compose `extra_hosts` + published `8080`). On a typical Docker install you can switch it to `http://tex:8080/compile` (Compose DNS). Either way you learn: **two services, one shared volume, one compile API**.

### Image size tradeoff

`Dockerfile.tex` installs a **focused** Debian TeX set (`texlive-latex-base/recommended/extra` + recommended fonts + `latexmk`), not `texlive-full` and not `texlive-fonts-extra`. Measured here: **`tex` ≈ 991MB**, **`app` ≈ 254MB**. A full TeX Live image is multi‑GB.

---

## Local run (without Docker)

```bash
python -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env
uvicorn app.main:app --reload --host 0.0.0.0 --port 8000
```

Open http://localhost:8000

Without Compose, `TEX_COMPILE_URL` is empty → **`.tex` only** (no PDF). To get PDFs locally, either use Compose or point `TEX_COMPILE_URL` at a running compile sidecar.

---

## LLM configuration

Set **one** provider in `.env` (see `.env.example`):

| Variable | Purpose |
|----------|---------|
| `OPENAI_API_KEY` | OpenAI or any OpenAI-compatible endpoint |
| `OPENAI_BASE_URL` | Default `https://api.openai.com/v1` |
| `OPENAI_MODEL` | Default `gpt-4o-mini` |
| `ANTHROPIC_API_KEY` | Anthropic Messages API |
| `ANTHROPIC_MODEL` | Default `claude-opus-5-5` (or `claude-sonnet-5-5`, cheaper) |
| `ANTHROPIC_EFFORT` | How hard Claude thinks: `low` / `medium` (default) / `high` |
| `AI_PROVIDER` | Only if both keys are set: `anthropic` or `openai` |
| `MOCK_LLM` | `1` = offline bank-fill (no API key) |
| `SUPABASE_URL` | Optional: your Supabase project URL (cloud backup) |
| `SUPABASE_SECRET_KEY` | Optional: Supabase secret key `sb_secret_…` (cloud backup) |
| `TEX_COMPILE_URL` | Set by Compose to `http://tex:8080/compile` |

If both LLM keys are set, **Claude wins** unless `AI_PROVIDER=openai`.

The badge under **Generate** shows which AI is in use (Claude, practice mode, or no key). **Test connection** sends a tiny message to check the key, model and credits. Each result says who made it, e.g. *Tailored by Claude · claude-opus-5-5 · 41s · 12k in / 3k out tokens*.

### Offline demo (no API key)

```bash
# in .env
MOCK_LLM=1
docker compose up --build
```

---

## Where to put your real files

| Path | What it is |
|------|------------|
| `data/experience_bank.yaml` | **Your** roles, bullets, skills, and CHECK/TODO/pre-launch flags |
| `data/background.md` | Voice, career story, letter constraints |
| `data/resume_template.tex` | sb2nov LaTeX layout only. Name, contact, education, skills and projects are filled from the master resume |
| `data/master_versions.json` | Every saved master resume (original + uploads). The one in use is copied to `experience_bank.yaml` |
| `data/output/` | Generated `resume-*.tex`, `resume-*.pdf`, `cover-letter-*.md` |

### Master resume: preview, upload, switch

Open **Master resume** on the Tailor page to see it as a PDF (built with the
same LaTeX template) or as readable text. **Upload a resume** takes a PDF or
Word (.docx) file, has the AI turn it into the experience-bank format (copying
facts only; anything unsure or not found in the file is marked `check`), and
shows it for review. Then pick **Use this resume**, **Save, keep current**, or
**Discard**. Earlier versions stay in the "Showing" list so you can switch back.
An uploaded file can't carry the `pre_launch` / `send_after_ga` notes, so keep
those in your hand-edited version. Raw editing is under **Advanced**.

---

## Bullet flags (read before sending)

| Flag | Meaning |
|------|---------|
| `public_safe` | Preferred default for applications |
| `check` | Needs your confirmation (product names, stage counts, etc.) |
| `todo` | Incomplete — don’t invent the missing outcome |
| `pre_launch` | Safer pre-GA wording; prefer when launch claims are uncertain |
| `send_after_ga` | Do not use until the named products are GA / public |

Notable open items: IBM release / AI agent public names; OIDC TODO outcomes; Tesla six- vs seven-stage.

---

## Repo layout

```
app/                 FastAPI app, HTML/CSS
  main.py            Routes + UI
  tailor.py          Prompts + file I/O
  pdf.py             Calls the tex sidecar
  llm.py             OpenAI-compatible / Anthropic client
  config.py          Settings from env
tex_service/
  compile_server.py  Tiny HTTP wrapper around latexmk
data/
  experience_bank.yaml
  background.md
  resume_template.tex
  output/
Dockerfile           Python app image
Dockerfile.tex       TeX Live sidecar image
docker-compose.yml   app + tex, shared ./data mount
.env.example
requirements.txt
```

---

## What you’re learning (Docker)

| Concept | In this project |
|---------|-----------------|
| **Image** | Two recipes: `Dockerfile` (Python app) and `Dockerfile.tex` (TeX sidecar). |
| **Container** | Running instances of those images (`docker compose up`). |
| **Volume / bind mount** | `./data` mounted into **both** services so `.tex` written by `app` is visible to `tex`, and the PDF lands back on the host. |
| **Compose** | Wires `app` + `tex`, env, depends_on, and internal DNS (`http://tex:8080`) in one command. |

---

## Cloud backup (Supabase, optional)

Out of the box everything lives in `data/` on your computer. If you add Supabase
keys, Tailor also keeps a copy in your own free Supabase project, so your data is
not only on one machine:

| What | Where in Supabase |
|------|-------------------|
| Profile, master resume (`experience_bank.yaml`), `background.md` | `tailor_docs` table |
| Saved applications (company, role, link, job description) | `tailor_docs` table |
| Files saved with an application (PDF, `.tex`, cover letter) | private Storage bucket `tailor` |

**Set it up once (about 5 minutes):**

1. Sign up at [supabase.com](https://supabase.com) and create a new project (free plan).
   Pick a region near you. Save the database password somewhere safe; Tailor doesn't need it.
2. In the project, open **SQL Editor → New query**, paste everything from
   [`supabase/setup.sql`](supabase/setup.sql), and press **Run**.
3. Open **Project Settings → API Keys**. Copy your **Project URL** and a **secret key**
   (starts with `sb_secret_`). Put them in `fun/.env` on your computer:
   ```
   SUPABASE_URL=https://your-project.supabase.co
   SUPABASE_SECRET_KEY=sb_secret_...
   ```
   Never share the secret key or commit it; `.env` is git-ignored.
4. Restart: `docker compose up --build -d`. The top bar shows **Cloud backup on**
   once the first sync finishes. Click it any time to sync again.

**How syncing works:** every save goes to both your computer and Supabase. On start
(and when you click the cloud button), Tailor compares both sides: anything missing on
one side is copied over, and if both changed, the newer one wins. A file replaced by the
cloud copy is kept next to it as `*.before-cloud`, and applications deleted on another
computer are moved to `data/trash/`. On a new computer, clone the repo, add the same
`.env`, and start Tailor: your data comes down from the cloud.

**Good to know:** free Supabase projects pause after a week without use. If the top bar
says **Cloud problem**, open the Supabase dashboard and press **Restore project**, then
click the cloud button. The free plan has no automatic backups, so your computer's
`data/` folder is your backup copy.

---

## Matches (jobs from LinkedIn alerts)

The **Matches** page collects jobs from your LinkedIn job alert emails, so you can
tailor and track them in one place. You still apply yourself; nothing is sent anywhere.

How it works:
1. A Gmail filter puts LinkedIn alerts under a label (default **Job Alerts**).
2. Every `MATCHES_CHECK_HOURS` (default 6) while the app runs, or when you press
   **Check now**, Tailor reads that label over IMAP (read-only) and pulls out each
   job's title, company and location. LinkedIn itself is never scraped.
3. For each new job it looks for the same job on the company's own careers site via
   the free public job lists of Greenhouse, Lever and Ashby, and saves the full
   description. If it can't find it (Workday or custom sites), the match says
   **Needs description** and you paste it in.
4. **Tailor** opens the Tailor page with the description and the application form
   filled in. Generating marks the match *Tailored*; saving the application marks it
   *Applied*. AI is only used when you press Generate.

Setup (in `fun/.env`, never in chat or git):

```
GMAIL_ADDRESS=you@gmail.com
GMAIL_APP_PASSWORD=xxxx xxxx xxxx xxxx   # Google account > Security > App passwords (needs 2-Step Verification)
GMAIL_LABEL=Job Alerts                   # optional, exact label name
MATCHES_CHECK_HOURS=6                    # optional, 0 = only when you press Check now
```

Matches are saved in `data/matches.json` (git-ignored) and copied to Supabase when cloud
backup is on. Tests: `cd fun && python -m pytest -q`.

## Health check

```bash
curl http://localhost:8000/health
docker compose exec tex python3 -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8080/health').read().decode())"
```

---

## Honesty rule

Prompts instruct the model: only use facts from the experience bank and background; respect CHECK/TODO/pre-launch flags; tailor wording and selection; never fabricate. Still review every output before you send it.
