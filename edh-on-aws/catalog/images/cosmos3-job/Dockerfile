# cosmos3-job: the Cosmos 3 Nano job image of the EDH job catalog (image key cosmos3-job).
# Built by build.sh from vLLM-Omni's Cosmos 3 image, which already has everything the job needs: Python 3.12 with
# boto3 (the run contract's S3 client), vLLM-Omni, the Cosmos guardrail package, and ffmpeg with libx264 and AV1
# decoders. This layer adds only the entrypoint and its pins. `pai edh admin catalog images` then appends the
# run-contract layer (edh-on-aws/catalog/job-layer).
ARG BASE_IMAGE
FROM ${BASE_IMAGE}
ARG BASE_SOURCE

USER root
# Offline only: the weights come from the staged bundle under /scratch, never from Hugging Face; no telemetry.
ENV HF_HOME=/scratch/cosmos3/hf-cache \
    XDG_CACHE_HOME=/scratch/cosmos3/cache \
    HF_HUB_OFFLINE=1 \
    TRANSFORMERS_OFFLINE=1 \
    HF_HUB_DISABLE_TELEMETRY=1 \
    VLLM_NO_USAGE_STATS=1 \
    DO_NOT_TRACK=1 \
    PYTHONUNBUFFERED=1

COPY versions.env /etc/cosmos3-job/versions.env
COPY cosmos3_job.py /opt/pai-cosmos/cosmos3_job.py
RUN chmod 0644 /etc/cosmos3-job/versions.env /opt/pai-cosmos/cosmos3_job.py \
 && mkdir -p /scratch && chmod 1777 /scratch \
 && /usr/bin/python3 /opt/pai-cosmos/cosmos3_job.py self-check

LABEL org.opencontainers.image.title="cosmos3-job" \
      org.opencontainers.image.description="Cosmos 3 Nano video-to-video job for the EDH job catalog" \
      org.opencontainers.image.base.name="${BASE_SOURCE}" \
      ai.pai.feature.cosmos3-job=v1

# No EXPOSE: vLLM-Omni listens on 127.0.0.1 inside the job. Runs as root, like the other catalog images.
WORKDIR /scratch
ENTRYPOINT ["/usr/bin/python3", "/opt/pai-cosmos/cosmos3_job.py"]
CMD ["generate"]
