FROM python:3.13-slim-trixie

# `time` is required by the esolang-battle-2 worker (/usr/bin/time -v)
RUN apt-get -y update --fix-missing && \
    apt-get install -y --no-install-recommends time && \
    rm -rf /var/lib/apt/lists/*

# Libraries available to the submitted programs
RUN pip install --no-cache-dir numpy==2.3.5 scipy==1.16.3

# Home directory of the unprivileged user that runs the submitted programs.
# Only the per-testcase working directories created by the judge are writable by it.
RUN mkdir -p /sandbox && chmod 755 /sandbox

WORKDIR /tmp
COPY judge.py /opt/judge/judge.py
COPY run.sh /bin/script
RUN chmod 755 /bin/script && chmod 644 /opt/judge/judge.py
