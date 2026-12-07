"""Retrieval-Augmented Generation: parsing, chunking, hybrid search, citations."""

from .chunking import chunk_text, chunk_with_metadata
from .parsers import guess_title, parse_bytes, parse_file
from .retriever import (
    BM25Index,
    CrossEncoderReranker,
    HybridRetriever,
    LLMReranker,
    RetrievedChunk,
    cross_encoder_available,
    rrf_fuse,
    weighted_fuse,
)
from .service import KnowledgeService, build_knowledge
from .store import Document, StoredChunk, VectorStore

__all__ = [
    "BM25Index",
    "CrossEncoderReranker",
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
    "cross_encoder_available",
    "guess_title",
    "parse_bytes",
    "parse_file",
    "rrf_fuse",
    "weighted_fuse",
]
