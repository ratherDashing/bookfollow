# bookfollow reuses BookBridge's EPUB parser and alignment maths, so it builds on that image.
FROM ghcr.io/cporcellijr/bookbridge:latest
COPY app/ /bf/
EXPOSE 8092 8093 8094
ENTRYPOINT ["python3", "-u", "/bf/server.py"]
