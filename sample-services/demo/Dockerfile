# A static binary (CGO_ENABLED=0), so it needs nothing from the image it runs
# on; -trimpath and -s -w leave out build paths and debug symbols.
FROM public.ecr.aws/docker/library/golang:1.27-alpine AS build
WORKDIR /src
COPY go.mod *.go ./
RUN CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o /demo .

FROM public.ecr.aws/docker/library/alpine:3.22
# curl for the mesh's standard health check (curl /health), jq to read the
# JSON every service answers with from a shell inside the task, and
# bind-tools for dig, to show what a name resolves to from inside the mesh.
RUN apk add --no-cache curl jq bind-tools
COPY --from=build /demo /usr/local/bin/demo
EXPOSE 8080
ENTRYPOINT ["/usr/local/bin/demo"]
