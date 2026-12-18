FROM python:3.12-slim
RUN useradd --create-home agent && mkdir -p /app && chown agent /app
WORKDIR /app
COPY houseRules.md /app/houseRules.md
