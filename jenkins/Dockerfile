# Jenkins controller with the tools the pipeline needs: the Docker CLI (+ buildx) and kubectl.
# Builds run on this controller and use the host's Docker engine through the mounted socket.
FROM jenkins/jenkins:lts-jdk21

USER root

COPY --from=docker:cli /usr/local/bin/docker /usr/local/bin/docker
COPY --from=docker/buildx-bin:latest /buildx /usr/libexec/docker/cli-plugins/docker-buildx

RUN ARCH="$(dpkg --print-architecture)" \
 && KVER="$(curl -fsSL https://dl.k8s.io/release/stable.txt)" \
 && curl -fsSLo /usr/local/bin/kubectl "https://dl.k8s.io/release/${KVER}/bin/linux/${ARCH}/kubectl" \
 && chmod +x /usr/local/bin/kubectl \
 && docker --version && kubectl version --client

# Stays root so the jobs can use /var/run/docker.sock from Docker Desktop without extra group
# setup. Fine for a local lab machine; don't expose this Jenkins to the internet.
