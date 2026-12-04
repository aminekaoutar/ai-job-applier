# The whole job-search project in one image: tracker web app, auto-apply (headless Chromium),
# daily search, recruiter-mail forwarding, Claude Code CLI, Bun portal CLIs, LaTeX templates.
#
#   docker compose up -d                 tracker on http://localhost:8765 + scheduler
#   docker compose run --rm app claude   log in to Claude Code once (kept in a volume)
#
# Secrets never go into the image: compose passes them from the gitignored .env at run time
# (python3 tools/docker_env.py writes it on the Mac from the Keychain).
FROM debian:bookworm-slim

ENV DEBIAN_FRONTEND=noninteractive \
    LANG=C.UTF-8 \
    LC_ALL=C.UTF-8 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    BUN_INSTALL=/usr/local/bun \
    PLAYWRIGHT_BROWSERS_PATH=/opt/playwright \
    PATH=/usr/local/bun/bin:$PATH

# LaTeX (lualatex CV, xelatex cover letter), PDF tools, Python, Node (Claude Code CLI), Chromium
# (prints the tailored CVs to PDF), fonts so French accents render, git and shell tools.
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      texlive-luatex texlive-latex-extra texlive-xetex \
      texlive-fonts-extra texlive-fonts-recommended \
      poppler-utils chromium fonts-dejavu fonts-liberation \
      python3 python3-pip python3-venv \
      nodejs npm \
      git curl ca-certificates unzip jq less procps tzdata \
      libatomic1 \
 && rm -rf /var/lib/apt/lists/*

# Python libraries the tools use.
RUN pip3 install --no-cache-dir --break-system-packages \
      pypdf pyyaml openpyxl==3.1.5 pillow playwright langsmith

# Playwright's own Chromium for auto-apply (headless), with its system libraries.
RUN python3 -m playwright install --with-deps chromium \
 && chmod -R a+rx /opt/playwright

# Bun runs the job-portal search CLIs under .agents/skills/*/cli.
RUN curl -fsSL https://bun.sh/install | bash \
 && ln -sf /usr/local/bun/bin/bun /usr/local/bin/bun

# Claude Code CLI: CV tailoring and form answers call `claude -p`.
RUN npm install -g @anthropic-ai/claude-code \
 && npm cache clean --force

# Non-root user, so files written into the bind-mounted repo are not root-owned.
ARG UID=1000
ARG GID=1000
RUN groupadd -g ${GID} app 2>/dev/null || true \
 && useradd -m -u ${UID} -g ${GID} -s /bin/bash app \
 && mkdir -p /secrets && chown ${UID}:${GID} /secrets \
 && git config --system --add safe.directory '*'

USER app
WORKDIR /workspace
ENV AJA_IN_DOCKER=1 \
    AJA_SECRETS_DIR=/secrets \
    TZ=Europe/Paris

CMD ["bash"]
