# A benchmark's environment with Claude Code added. Built without network access: ModelLab fetches the
# package from the npm registry and checks its hash first.
ARG ENVIRONMENT
FROM ${ENVIRONMENT}
ADD claude-code.tgz /opt/claude-code/
RUN ln -s /opt/claude-code/package/claude /usr/local/bin/claude
COPY --chmod=0755 start-trial.sh /usr/local/bin/start-trial
RUN mkdir /work && chown 1000:1000 /work
