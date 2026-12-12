#!/bin/sh
set -eu
: "${EGRESS_SUBNET:?}"
sed "s|@EGRESS_SUBNET@|$EGRESS_SUBNET|g" /etc/egress-proxy/tinyproxy.conf.tmpl > /tmp/tinyproxy.conf
exec tinyproxy -d -c /tmp/tinyproxy.conf
