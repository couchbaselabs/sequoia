# sequoiatools/query_index_manager: dataset-driven indexes, query workload and health checks (REST only, no SDK).
# Build: docker build -t sequoiatools/query_index_manager containers/query_index_manager
# recall_check ground truth: BigANN queries and /gnd/idx_*M.ivecs from the bigann_gnd data image, MS MARCO sparse
# queries (queries.dev.csr) from the query_manager image (both linux/amd64 only). Sparse ground truth is computed
# by recall_groundtruth from the loaded collection.vecs: the image's base_*.dev.gt are for other row sets
FROM --platform=linux/amd64 sequoiatools/bigann_gnd:1 AS gnd
FROM --platform=linux/amd64 sequoiatools/query_manager:dev AS qm

FROM --platform=linux/amd64 python:3.11-slim

WORKDIR /app
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt
COPY --from=gnd /gnd/ /gnd/
COPY --from=qm /queries.dev.csr /
COPY datasets /app/datasets
COPY query_index_manager_unified.py /app/

ENTRYPOINT ["python3", "-u", "/app/query_index_manager_unified.py"]
