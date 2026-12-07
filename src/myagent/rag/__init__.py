"""Retrieval-Augmented Generation: parsing, chunking, hybrid search, citations."""

from .chunking import chunk_text, chunk_with_metadata
from .parsers import guess_title, parse_bytes, parse_file
from .retriever import BM25Index, HybridRetriever, LLMReranker, RetrievedChunk, rrf_fuse, weighted_fuse
from .service import KnowledgeService, build_knowledge
from .store import Document, StoredChunk, VectorStore

__all__ = [
    "BM25Index",
    "Document",
    "HybridRetriever",
    "KnowledgeService",
    "LLMReranker",
    "RetrievedChunk",
    "StoredChunk",
    "VectorStore",
    "build_knowledge",
    "chunk_text",
    "chunk_with_metadata",
    "guess_title",
    "parse_bytes",
    "parse_file",
    "rrf_fuse",
    "weighted_fuse",
]
