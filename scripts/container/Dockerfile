# Use the local Docker Engine builder. The installer sends only the named files.
FROM hpretl/iic-osic-tools@sha256:b3a754709b6d71bf11ce9357c07d2d63b6a4562c2a36b20c1dde33dd0079a9b4
USER root
ENV HOME=/root DEBIAN_FRONTEND=noninteractive
SHELL ["/bin/bash", "-eo", "pipefail", "-c"]
RUN sed -i 's|http://|https://|g' /etc/apt/sources.list.d/ubuntu.sources && \
    apt-get -o Dir::Etc::sourcelist=sources.list.d/ubuntu.sources -o Dir::Etc::sourceparts=- update && \
    apt-get install -y --no-install-recommends tcl-dev tk-dev libcairo2-dev libglu1-mesa-dev m4 bison flex

# gLayout 0.1.2 (OpenFASOC Team) needs NumPy 1.24, unlike the system Python.
ENV UV_PYTHON_INSTALL_DIR=/opt/python UV_NATIVE_TLS=true PIP_DISABLE_PIP_VERSION_CHECK=1
RUN python3 -m venv /opt/bootstrap && /opt/bootstrap/bin/pip install --no-cache-dir uv==0.11.3 && \
    /opt/bootstrap/bin/uv python install 3.11.15 && \
    /opt/bootstrap/bin/uv venv --python 3.11.15 --seed /opt/mg-venv
COPY requirements-lock.txt /opt/requirements-lock.txt
RUN /opt/mg-venv/bin/pip install --no-cache-dir -r /opt/requirements-lock.txt && /opt/mg-venv/bin/pip check

RUN curl -fsSL --retry 3 https://www.klayout.org/downloads/Ubuntu-24/klayout_0.30.10-1_amd64.deb -o /tmp/klayout.deb && \
    echo '558ea6d6729cd119041481d22099a5c080ef59e3ebc17da9aa301d11a7faf407  /tmp/klayout.deb' | sha256sum -c - && \
    apt-get install --no-install-recommends -y /tmp/klayout.deb && unlink /tmp/klayout.deb

ENV PATH=/opt/eda/bin:/foss/tools/bin:/usr/local/bin:/usr/bin:/bin MG_KLAYOUT=/usr/bin/klayout
RUN git clone --depth=1 --branch 8.3.709 https://github.com/RTimothyEdwards/magic.git /opt/magic && \
    cd /opt/magic && ./configure --prefix=/opt/eda && make -j4 && make install
RUN git clone --depth=1 --branch 1.5.323 https://github.com/RTimothyEdwards/netgen.git /opt/netgen && \
    cd /opt/netgen && ./configure --prefix=/opt/eda && make -j4 && make install

COPY scripts/build_ihp_magic.py scripts/install_ihp.py /opt/setup/
ENV MG_VENV=/opt/mg-venv MG_MAGIC=/opt/eda/bin/magic MG_NETGEN=/opt/eda/bin/netgen
RUN /opt/mg-venv/bin/python /opt/setup/build_ihp_magic.py /opt/magic && \
    /opt/mg-venv/bin/python /opt/setup/build_ihp_magic.py /opt/magic --sky130-pnp
RUN /opt/mg-venv/bin/python /opt/setup/install_ihp.py

# Keep Python bindings for the solver away from the layout interpreter.
RUN printf '%s\n' '#!/bin/sh' \
    'export PYTHONPATH=/foss/tools/openems/local/lib/python3.12/dist-packages' \
    'exec /usr/bin/python3 "$@"' >/opt/eda/bin/em-python && chmod 755 /opt/eda/bin/em-python
ENV MG_OPENEMS_PYTHON=/opt/eda/bin/em-python \
    LD_LIBRARY_PATH=/foss/tools/openems/lib:/foss/tools/ngspice/lib:/foss/tools/iverilog/lib \
    PYTHONDONTWRITEBYTECODE=1
RUN /opt/eda/bin/em-python -c 'from openEMS import openEMS; from CSXCAD import ContinuousStructure' && \
    apt-get install -y --no-install-recommends qtwayland5
# KLayout is linked to the base system Python. Isolate its GF180 PCells
# from both OSIC's gdsfactory 9 and the Python 3.11 layout engine.
COPY scripts/container/requirements-pcells.txt /opt/setup/
RUN /usr/bin/python3 -m venv "$MG_VENV/share/mg/klayout-pcells" && \
    "$MG_VENV/share/mg/klayout-pcells/bin/python" -m pip install --no-cache-dir -r /opt/setup/requirements-pcells.txt && \
    "$MG_VENV/share/mg/klayout-pcells/bin/python" -m pip check
LABEL org.opencontainers.image.title="MG local toolchain with gLayout by the OpenFASOC Team"
USER 1000:1000
WORKDIR /tmp
ENTRYPOINT ["/bin/bash"]
