import logging

from fastapi import UploadFile
from pypdf import PdfReader

from server.services.rag import bm25_store
from server.services.rag.bm25_service import create_bm25_index
from server.services.rag.chroma_service import (
    get_collection_count,
    store_embeddings,
)
from server.services.rag.embedding_service import generate_embeddings
from server.services.rag.parent_child_service import create_parent_child_chunks
from server.services.rag.pdf_service import extract_text_from_pdf
from server.services.rag.text_cleaner import clean_text
from server.services.rag.upload_service import save_uploaded_file

logger = logging.getLogger(__name__)


def process_document(
    file: UploadFile,
    user_id: int,
    conversation_id: int,
):
    """
    Complete document processing pipeline.
    """

    # Save PDF. The name on disk is generated; display_name is what the user
    # actually uploaded, kept for the documents list and the chunk metadata.
    file_path, display_name, s3_key = save_uploaded_file(file, user_id)

    # Get PDF page count
    page_count = len(PdfReader(str(file_path)).pages)

    # Extract text
    text = extract_text_from_pdf(str(file_path))

    # Clean text
    text = clean_text(text)

    # Create parent-child chunks
    parent_child_pairs = create_parent_child_chunks(text)

    # Child chunks are used for retrieval
    child_chunks = [
        item["child"]
        for item in parent_child_pairs
    ]

    # Parent chunks are kept for returning broader context
    parent_chunks = [
        item["parent"]
        for item in parent_child_pairs
    ]

    # Create BM25 index and store in bm25_store
    bm25_store.bm25_index = create_bm25_index(child_chunks)
    bm25_store.document_chunks = child_chunks

    bm25_store.document_metadata = [
        {
            "user_id": user_id,
            "conversation_id": conversation_id,
        }
        for _ in child_chunks
    ]

    # Generate embeddings
    embeddings = generate_embeddings(child_chunks)

    # Store embeddings in ChromaDB
    store_embeddings(
        chunks=child_chunks,
        embeddings=embeddings,
        filename=display_name,
        parent_chunks=parent_chunks,
        user_id=user_id,
        conversation_id=conversation_id,
    )

    logger.info(
        "Stored %d chunks; collection now holds %d",
        len(child_chunks),
        get_collection_count(),
    )

    return {
    "message": "File uploaded successfully.",
    "filename": display_name,
    "file_path": str(file_path),
    "s3_key": s3_key,
    "page_count": page_count,
    "characters": len(text),
    "chunks": len(child_chunks),
    "embedding_count": len(embeddings),
    "embedding_dimension": (
        len(embeddings[0])
        if len(embeddings) > 0
        else 0
    ),
}
