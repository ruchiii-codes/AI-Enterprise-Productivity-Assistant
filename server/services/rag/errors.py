"""Document faults that are the file's problem, not the server's.

A PDF that cannot be parsed, or that holds no extractable text, used to reach
the API as whatever pypdf happened to raise -- EmptyFileError for a zero-byte
upload, PdfStreamError for a truncated one, and ZeroDivisionError from the
BM25 index for a valid PDF with nothing in it. None of those were caught, so
all three arrived as HTTP 500 and the user was told the server had failed
when the server had worked correctly and the file was unusable.

Raised as its own type so the upload route can answer 400 with something the
user can act on -- the file is wrong, and no amount of retrying will change
that -- while a genuine fault still reaches the 500 handler.
"""


class InvalidDocument(Exception):
    """An uploaded file cannot be ingested.

    `detail` is written for the person who chose the file. It names what was
    wrong with it and, where there is one, what to do instead; it never
    carries a parser message, which describes the byte offset at which a
    stream ended and means nothing to anyone uploading a resume.
    """

    def __init__(self, detail: str):
        self.detail = detail

        super().__init__(detail)


# Messages rather than pre-built exceptions: an exception instance reused
# across raises carries the first one's traceback with it.
UNREADABLE_PDF = (
    "This PDF could not be read. It may be empty, corrupted, or not a "
    "PDF file. Please check the file and try uploading it again."
)

NO_EXTRACTABLE_TEXT = (
    "No text could be extracted from this PDF. If it is a scan or a "
    "photograph of a document, it needs to be converted to a text-based "
    "PDF before WorkMind can answer questions about it."
)
