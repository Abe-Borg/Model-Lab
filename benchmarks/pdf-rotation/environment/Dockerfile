# What the agent works in and what the checks run in. Built without network access: the base image is
# pinned by digest, and ModelLab fetches the files listed in benchmark.toml and checks their hashes.
FROM python:3.13@sha256:c755b9da2bbf247d2ee0b9ea65436657f28b6e16fe086a8f5a3db99eea1d46de
COPY downloads/ /tmp/downloads/
RUN pip install --no-cache-dir --no-index --no-deps --root-user-action=ignore /tmp/downloads/*.whl \
    && rm -r /tmp/downloads
# ModelLab runs agents, and the project under test, as user 1000.
RUN useradd --uid 1000 --create-home --shell /bin/bash developer
