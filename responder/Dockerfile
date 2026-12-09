# The responder's toolbox: stdlib Python, no package manager use at runtime, no network tools
# beyond what the commands need. Runs non-root with a read-only filesystem (compose).
FROM python:3.12.16-alpine3.24
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
COPY responder/tools.py /usr/local/lib/responder/tools.py
RUN adduser -D -H -u 10002 -s /bin/sh responder \
    && chmod 0755 /usr/local/lib/responder/tools.py \
    && for cmd in q logs changes alerts db act; do \
         ln -s /usr/local/lib/responder/tools.py "/usr/local/bin/$cmd"; \
       done
USER 10002:10002
WORKDIR /tmp
# Idles until someone opens a shell (make responder-shell); compose sets init: true.
CMD ["sleep", "2147483647"]
