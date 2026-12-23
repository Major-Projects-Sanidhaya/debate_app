FROM grafana/alloy:v1.23.0
COPY config.alloy /etc/alloy/config.alloy
CMD ["run", "--storage.path=/tmp/alloy", "--disable-reporting", "/etc/alloy/config.alloy"]
