# bookfollow reuses BookBridge's EPUB parser and alignment maths, so it builds on that image.
# Pinned to the BookBridge release it was tested with; build with --build-arg BOOKBRIDGE=<tag>
# to match the one you run.
ARG BOOKBRIDGE=7.19.0
FROM ghcr.io/cporcellijr/bookbridge:${BOOKBRIDGE}
COPY app/ /bf/
EXPOSE 8092 8093 8094
ENTRYPOINT ["python3", "-u", "/bf/server.py"]
