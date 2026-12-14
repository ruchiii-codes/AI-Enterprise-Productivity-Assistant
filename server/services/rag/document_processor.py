import logging

from fastapi import UploadFile
from pypdf import PdfReader
from pypdf.errors import PdfReadError

from server.config import settings
from server.services.rag import bm25_store, pgvector_service
from server.services.rag.bm25_service import create_bm25_index
from server.services.rag.chroma_service import (
    get_collection_count,
    store_embeddings,
)
from server.services.rag.embedding_service import generate_embeddings
from server.services.rag.errors import (
    NO_EXTRACTABLE_TEXT,
    UNREADABLE_PDF,
    InvalidDocument,
)
from server.services.rag.parent_child_service import create_parent_child_chunks
from server.services.rag.pdf_service import extract_text_from_pdf
from server.services.rag.text_cleaner import clean_text
from server.services.rag.upload_service import save_uploaded_file

logger = logging.getLogger(__name__)


def _mirror_to_postgres(
    chunks,
    embeddings,
    filename,
    parent_chunks,
    user_id,
    conversation_id,
):
    """Write the same chunks to Postgres, whichever store answers reads.

    Writing both on every upload is what lets VECTOR_STORE be flipped in
    either direction with no backfill and no deployment.

    While Chroma is authoritative a failure here is logged and swallowed: the
    upload did work, the user can search, and reporting an error would be
    false. Once Postgres answers reads the same failure means the document is
    unsearchable, so it is raised and the upload fails honestly.
    """
    if not pgvector_service.is_available():
        return

    try:
        stored = pgvector_service.store_embeddings(
            chunks=chunks,
            embeddings=embeddings,
            filename=filename,
            parent_chunks=parent_chunks,
            user_id=user_id,
            conversation_id=conversation_id,
        )

    except Exception:
        logger.exception(
            "Could not mirror %d chunks to Postgres", len(chunks)
        )

        if settings.pgvector_reads:
            raise

        return

    logger.info("Mirrored %d chunks to Postgres", stored)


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
    #
    # The first point at which the bytes are actually parsed, so this is where
    # an unusable upload announces itself: EmptyFileError for a zero-byte
    # file, PdfStreamError for a truncated or non-PDF one. Both subclass
    # PdfReadError. Uncaught, they reached the route as HTTP 500 and told the
    # user the server had failed, when the server had worked and the file was
    # not a readable PDF.
    try:
        page_count = len(PdfReader(str(file_path)).pages)

    except PdfReadError as unreadable:
        # The parser's own message names a byte offset at which a stream
        # ended, which means nothing to someone uploading a resume. Logged,
        # not shown.
        logger.warning(
            "Rejected unreadable PDF from user %s: %s", user_id, unreadable
        )

        raise InvalidDocument(UNREADABLE_PDF) from unreadable

    # Extract text
    text = extract_text_from_pdf(str(file_path))

    # Clean text
    text = clean_text(text)

    # Create parent-child chunks
    parent_child_pairs = create_parent_child_chunks(text)

    # A PDF that parsed but holds no extractable text -- a scan, or a page of
    # images. Everything downstream assumes at least one chunk: BM25Okapi
    # divides by the corpus size to get its average document length and raises
    # ZeroDivisionError on an empty list, which is the 500 this path produced.
    # Checked on the chunks rather than on `text`, so that a file holding only
    # whitespace or characters the cleaner strips is caught too.
    if not parent_child_pairs:
        logger.warning(
            "Rejected PDF with no extractable text from user %s (%d page(s))",
            user_id,
            page_count,
        )

        raise InvalidDocument(NO_EXTRACTABLE_TEXT)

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

    # The filename belongs here as much as in the vector store's metadata.
    # A chunk that only BM25 found is not among the semantic candidates, so
    # this dict is the only description of it that exists -- and without a
    # filename it reached the prompt as "Untitled document" and the client as
    # a bare "Source 2", listed under an answer it had nothing to do with.
    # The client keys its source list on filename, so a missing one is not a
    # blank label but an entry that cannot be deduplicated away either.
    bm25_store.document_metadata = [
        {
            "filename": display_name,
            "user_id": user_id,
            "conversation_id": conversation_id,
        }
        for _ in child_chunks
    ]

    # Generate embeddings
    embeddings = generate_embeddings(child_chunks)

    # Store embeddings in ChromaDB. First, and still allowed to raise: it is
    # the default read path, so an upload that cannot be written here has not
    # really succeeded.
    store_embeddings(
        chunks=child_chunks,
        embeddings=embeddings,
        filename=display_name,
        parent_chunks=parent_chunks,
        user_id=user_id,
        conversation_id=conversation_id,
    )

    _mirror_to_postgres(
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
