#!/bin/bash
NS=$1
echo "--- Postgres row counts ---"
kubectl -n $NS exec deploy/postgres -- psql -U raguser -d ragdb -At -c "select 'chat_history', count(*) from chat_history union all select 'documents', count(*) from documents;"
echo "--- MinIO size ---"
kubectl -n $NS exec deploy/minio -- du -sh /data
echo "--- Qdrant points ---"
kubectl -n $NS port-forward svc/qdrant-service 16333:6333 >/dev/null 2>&1 &
PF=$!
sleep 3
curl -s localhost:16333/collections/rag_chunks | grep -o '"points_count":[0-9]*'
kill $PF
