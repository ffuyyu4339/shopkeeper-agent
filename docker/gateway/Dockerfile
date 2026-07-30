FROM nginxinc/nginx-unprivileged:1.28.0-alpine3.21
COPY docker/gateway/nginx.conf /etc/nginx/conf.d/default.conf
USER 101:101
EXPOSE 8080
