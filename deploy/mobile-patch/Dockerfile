# QuantDinger Mobile 7.1.1 with the local IBKR account-summary patch.
# Regenerate the patched chunk filename and importmap when the base image changes.
FROM ghcr.io/openbyteinc/quantdinger-mobile:7.1.1
COPY importmap.html /tmp/importmap.html
COPY CredentialDetail-WfmUtYnb-patched.js /usr/share/nginx/html/assets/CredentialDetail-WfmUtYnb-patched.js
RUN sed -i '/<head>/r /tmp/importmap.html' /usr/share/nginx/html/index.html
