FROM python:3

ENV LISTEN=0.0.0.0

COPY setup.py nx584_server nx584_client /tmp/pynx584/
COPY nx584/ /tmp/pynx584/nx584/
RUN pip install --no-cache-dir /tmp/pynx584

COPY .docker/entrypoint.sh /usr/local/bin/entrypoint.sh

RUN chmod +x /usr/local/bin/entrypoint.sh

EXPOSE 5007

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
