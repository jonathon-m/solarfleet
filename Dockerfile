FROM python:3.12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends openssh-client \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /opt/solfleet
COPY pyproject.toml README.md ./
COPY src ./src
COPY run.sh /run.sh
RUN pip install --no-cache-dir . && chmod +x /run.sh
EXPOSE 8741
CMD ["/run.sh"]
