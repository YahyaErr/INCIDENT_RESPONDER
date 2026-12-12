# The responder's only way out: HTTPS (CONNECT) to the Gemini API host, nothing else.
FROM alpine:3.24
RUN apk add --no-cache tinyproxy=1.11.3-r0
COPY infra/egress-proxy/tinyproxy.conf.tmpl infra/egress-proxy/filter infra/egress-proxy/start.sh /etc/egress-proxy/
USER 65534:65534
EXPOSE 8888
ENTRYPOINT ["sh", "/etc/egress-proxy/start.sh"]
