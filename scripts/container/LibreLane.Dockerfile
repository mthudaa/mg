# Keep the pinned LibreLane tools and replace its older Magic for new PDKs.
ARG LANE=ghcr.io/librelane/librelane:3.0.17
FROM ubuntu@sha256:168a88cc61bdd95c8f871e3903d4e0a525e340c2b28a70dadd6d1503ecc7c391 AS build
ENV DEBIAN_FRONTEND=noninteractive
SHELL ["/bin/bash", "-eo", "pipefail", "-c"]
RUN apt-get update && apt-get install -y --no-install-recommends \
    git ca-certificates build-essential tcl-dev tk-dev libcairo2-dev libglu1-mesa-dev m4 bison flex
RUN git clone --depth=1 --branch 8.3.709 https://github.com/RTimothyEdwards/magic.git /src && \
    cd /src && test "$(git rev-parse HEAD)" = 6ca126a72484ac58d1a7116fe5a32ce162b9a15c && \
    ./configure --prefix=/opt/magic && make -j4 && make install
# The Nix base has no distro dynamic linker. Copy only Magic's runtime
# dependencies into conventional paths outside /nix.
RUN mkdir /runtime && cd / && \
    ldd /opt/magic/lib/magic/tcl/{magicexec,magicdnull,*.so} | \
    awk '$2=="=>" && $3 ~ /^\// {print $3} $1 ~ /^\/lib64\// {print $1}' | \
    sort -u | xargs cp --parents -L -t /runtime && \
    cp -a --parents opt/magic /runtime && \
    cp -a /usr/share/tcltk /runtime/opt/magic/ && \
    sed -i "2i export TCL_LIBRARY=/opt/magic/tcltk/tcl8.6" /runtime/opt/magic/bin/magic

FROM ${LANE}
COPY --from=build /runtime/ /
ENV PATH=/opt/magic/bin:${PATH}
RUN ["bash", "-ec", "test \"$(magic --version)\" = 8.3.709"]
