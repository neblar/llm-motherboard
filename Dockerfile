FROM eceasy/cli-proxy-api:v8.0.79 AS cli-proxy
FROM python:3.13-slim-trixie AS package

WORKDIR /opt/llm-motherboard
COPY pyproject.toml .
COPY llm_motherboard/ llm_motherboard/
COPY deploy/config.yaml ./config.yaml
RUN python -m pip install --no-cache-dir --target=/app .

FROM gcr.io/distroless/python3-debian13 AS runtime
COPY --from=cli-proxy /CLIProxyAPI /CLIProxyAPI
COPY --from=package /app /app
COPY --from=package /opt/llm-motherboard/config.yaml /opt/llm-motherboard/config.yaml
ENV PYTHONPATH=/app \
    PYTHONDONTWRITEBYTECODE=1 \
    CLIPROXYAPI_EXECUTABLE=/CLIProxyAPI/CLIProxyAPI \
    CLIPROXYAPI_CONFIG_TEMPLATE=/opt/llm-motherboard/config.yaml \
    CLIPROXYAPI_CONFIG=/data/config.yaml
WORKDIR /CLIProxyAPI
EXPOSE 8319 8317 1455 54545
ENTRYPOINT ["/usr/bin/python", "-m", "llm_motherboard"]
CMD ["serve"]
