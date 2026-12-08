#!/bin/sh
# Renders nginx.conf with the obs subnet (the only source allowed to POST /hooks/alerts), then
# runs nginx in the foreground. The rendered file lives on the tmpfs.
set -eu
: "${OBS_SUBNET:?}"
sed "s|@OBS_SUBNET@|$OBS_SUBNET|g" /etc/read-gateway/nginx.conf > /tmp/nginx.conf
exec nginx -c /tmp/nginx.conf -g 'daemon off;'
