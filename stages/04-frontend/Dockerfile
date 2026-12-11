FROM node:24-alpine AS build
WORKDIR /app
COPY package.json package-lock.json ./
RUN npm ci
COPY . .
# 构建期注入提交号：产物里留一份 /version.json，镜像 label 里另有一份，二者必须一致。
# 不给 build-arg 时默认 unknown，source-build 会因不一致而拒绝出回执。
ARG VITE_BUILD_REVISION=unknown
ENV VITE_BUILD_REVISION=${VITE_BUILD_REVISION}
RUN npm run build && printf '{"revision":"%s"}\n' "$VITE_BUILD_REVISION" > dist/version.json

FROM nginx:1.27-alpine
COPY deploy/nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=build /app/dist /usr/share/nginx/html
