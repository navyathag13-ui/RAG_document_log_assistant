"""Score LlamaIndex retrievers on the same 15 benchmark questions as retrieval_eval.py.

The question is whether an off-the-shelf LlamaIndex pipeline beats the
project's own retrieval (bench/retrieval_eval.py: semantic hit@1 0.867,
hybrid alpha 0.7 hit@1 0.933). To keep it fair, LlamaIndex gets the same four
sample documents and the same embedding model (all-MiniLM-L6-v2), and is
scored with the same metrics:

  hit@k        is at least one of the top-k chunks from the expected document?
  keyword cov. fraction of expected keywords in the top-3 chunks' text

Retrievers compared:
  vector                 VectorStoreIndex, LlamaIndex's default SentenceSplitter
  vector (512/50)        the same with chunk_size 512 and overlap 50 tokens
  vector (128/12)        chunk_size 128 tokens, about the project's 500 characters
  bm25                   BM25Retriever (keyword only), at 512 and at 128 tokens
  fusion (vector+bm25)   QueryFusionRetriever, reciprocal-rank fusion of both,
                         no query rewriting (num_queries=1, so no LLM is needed)

Larger chunks hold more text, so keyword coverage is only comparable between
runs with similar chunk sizes; hit@k is the main number.

Needs:  pip install llama-index-core llama-index-embeddings-huggingface llama-index-retrievers-bm25
Run:    python bench/llamaindex_retrieval_eval.py
"""
import json
import sys
from pathlib import Path

from llama_index.core import Settings, SimpleDirectoryReader, VectorStoreIndex
from llama_index.core.node_parser import SentenceSplitter
from llama_index.core.retrievers import QueryFusionRetriever
from llama_index.embeddings.huggingface import HuggingFaceEmbedding
from llama_index.retrievers.bm25 import BM25Retriever

ROOT = Path(__file__).resolve().parent.parent
TOP_K = 5

Settings.embed_model = HuggingFaceEmbedding(model_name="sentence-transformers/all-MiniLM-L6-v2")
Settings.llm = None  # retrieval only

docs = SimpleDirectoryReader(str(ROOT / "data" / "sample_docs")).load_data()
questions = json.loads((ROOT / "tests" / "benchmark_questions.json").read_text())["questions"]


def nodes_for(splitter):
    return splitter.get_nodes_from_documents(docs)


default_nodes = nodes_for(SentenceSplitter())
small_nodes = nodes_for(SentenceSplitter(chunk_size=512, chunk_overlap=50))
tiny_nodes = nodes_for(SentenceSplitter(chunk_size=128, chunk_overlap=12))

vector = VectorStoreIndex(default_nodes).as_retriever(similarity_top_k=TOP_K)
vector_small = VectorStoreIndex(small_nodes).as_retriever(similarity_top_k=TOP_K)
bm25 = BM25Retriever.from_defaults(nodes=small_nodes, similarity_top_k=TOP_K)
fusion = QueryFusionRetriever(
    [VectorStoreIndex(small_nodes).as_retriever(similarity_top_k=TOP_K), bm25],
    similarity_top_k=TOP_K, num_queries=1, mode="reciprocal_rerank", use_async=False,
)
vector_tiny = VectorStoreIndex(tiny_nodes).as_retriever(similarity_top_k=TOP_K)
bm25_tiny = BM25Retriever.from_defaults(nodes=tiny_nodes, similarity_top_k=TOP_K)
fusion_tiny = QueryFusionRetriever(
    [VectorStoreIndex(tiny_nodes).as_retriever(similarity_top_k=TOP_K), bm25_tiny],
    similarity_top_k=TOP_K, num_queries=1, mode="reciprocal_rerank", use_async=False,
)

RETRIEVERS = {
    "vector (default splitter)": (vector, len(default_nodes)),
    "vector (512/50)": (vector_small, len(small_nodes)),
    "bm25 (512/50)": (bm25, len(small_nodes)),
    "fusion vector+bm25 (512/50)": (fusion, len(small_nodes)),
    "vector (128/12)": (vector_tiny, len(tiny_nodes)),
    "bm25 (128/12)": (bm25_tiny, len(tiny_nodes)),
    "fusion vector+bm25 (128/12)": (fusion_tiny, len(tiny_nodes)),
}


def doc_name(node) -> str:
    return Path(node.node.metadata.get("file_name", "")).name


results, misses = {}, {}
for name, (retriever, n_chunks) in RETRIEVERS.items():
    hits = {1: 0, 3: 0, 5: 0}
    coverage, missed = [], []
    for q in questions:
        got = retriever.retrieve(q["question"])
        for k in hits:
            if any(doc_name(n).startswith(q["primary_doc"]) for n in got[:k]):
                hits[k] += 1
        text = " ".join(n.node.get_content().lower() for n in got[:3])
        kws = q["expected_keywords"]
        coverage.append(sum(kw.lower() in text for kw in kws) / len(kws))
        if not any(doc_name(n).startswith(q["primary_doc"]) for n in got[:1]):
            missed.append(q["id"])
    n = len(questions)
    results[name] = {
        "chunks": n_chunks,
        "n_questions": n,
        "hit@1": round(hits[1] / n, 3),
        "hit@3": round(hits[3] / n, 3),
        "hit@5": round(hits[5] / n, 3),
        "keyword_coverage_top3": round(sum(coverage) / n, 3),
    }
    misses[name] = missed

out = ROOT / "bench" / "llamaindex_retrieval_results.json"
out.write_text(json.dumps({"results": results, "missed_top1": misses}, indent=2) + "\n")
print(json.dumps(results, indent=2))
print("missed at top-1:", json.dumps(misses))
print(f"Saved {out.relative_to(ROOT)}", file=sys.stderr)
