FROM alpine:3.23
# Package the upstream release used by compose.yaml for local kind nodes.
ARG RELEASE=RELEASE.2025-06-13T11-33-47Z
RUN set -eu; \
    case "$(apk --print-arch)" in \
      aarch64) arch=arm64; digest=61262e156433fd1d353accc8bc008bd236efb023bd878f13df2fdb285c0e026f ;; \
      x86_64)  arch=amd64; digest=668d3fa0334da86a481da79cc88740f751bf60d8cf15ff988f4bceafa22ca4b0 ;; \
      *) exit 1 ;; \
    esac; \
    wget -O /usr/local/bin/minio "https://github.com/minio/minio/releases/download/${RELEASE}/minio.linux-${arch}.${RELEASE}"; \
    echo "$digest  /usr/local/bin/minio" | sha256sum -c -; \
    chmod +x /usr/local/bin/minio
ENTRYPOINT ["/usr/local/bin/minio"]
