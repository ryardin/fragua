FROM node:24@sha256:2eff7bfe375e165896a9398f15ec98647a1882909c9fb31fca16dd3e1dfe3624
RUN corepack enable
ENV CI=true \
    COREPACK_ENABLE_DOWNLOAD_PROMPT=0 \
    COREPACK_HOME=/deps/corepack \
    COREPACK_NPM_REGISTRY=https://registry.npmjs.org \
    NO_UPDATE_NOTIFIER=1 \
    YARN_ENABLE_TELEMETRY=0 \
    YARN_GLOBAL_FOLDER=/deps/yarn \
    pnpm_config_verify_deps_before_run=false
