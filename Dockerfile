FROM eceasy/cli-proxy-api:v8.0.62 AS cli-proxy
FROM python:3.13-slim-trixie AS package

WORKDIR /opt/llm-motherboard
COPY pyproject.toml .
COPY llm_motherboard/ llm_motherboard/
RUN python -m pip install --no-cache-dir --target=/app .

FROM gcr.io/distroless/python3-debian13 AS runtime
COPY --from=cli-proxy /CLIProxyAPI /CLIProxyAPI
COPY --from=package /app /app
ENV PYTHONPATH=/app \
    PYTHONDONTWRITEBYTECODE=1 \
    CLIPROXYAPI_EXECUTABLE=/CLIProxyAPI/CLIProxyAPI \
    CLIPROXYAPI_CONFIG_TEMPLATE=/CLIProxyAPI/config.yaml \
    CLIPROXYAPI_CONFIG=/data/config.yaml
WORKDIR /CLIProxyAPI
VOLUME /data
EXPOSE 8317 1455 54545
ENTRYPOINT ["/usr/bin/python", "-m", "llm_motherboard"]
CMD ["serve"]
