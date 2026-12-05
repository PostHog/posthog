import re

import xmlsec
from lxml import etree
from onelogin.saml2.utils import OneLogin_Saml2_Utils
from onelogin.saml2.xml_utils import OneLogin_Saml2_XML

# xmlsec runs a Reference's transforms before it checks the digest. SAML core 5.4.4 allows only these;
# inclusive c14n is added because it is the XML-DSig default and runs no document-supplied code.
ALLOWED_REFERENCE_TRANSFORMS = frozenset(
    {
        "http://www.w3.org/2000/09/xmldsig#enveloped-signature",
        "http://www.w3.org/2001/10/xml-exc-c14n#",
        "http://www.w3.org/2001/10/xml-exc-c14n#WithComments",
        "http://www.w3.org/TR/2001/REC-xml-c14n-20010315",
        "http://www.w3.org/TR/2001/REC-xml-c14n-20010315#WithComments",
    }
)

_DS = "{http://www.w3.org/2000/09/xmldsig#}"
_XSLT_NAMESPACE = "{http://www.w3.org/1999/XSL/Transform}"

# xmlsec turns any other "#..." URI into an XPointer expression and evaluates it, outside the transform
# allowlist. SAML core 5.4.2 requires one Reference to the signed element's ID, so allow only "#" + an XML
# NCName, whose characters cannot end the quoted literal xmlsec splices it into.
_NAME_START_CHARS = (
    "A-Z_a-z\u00c0-\u00d6\u00d8-\u00f6\u00f8-\u02ff\u0370-\u037d\u037f-\u1fff\u200c\u200d"
    "\u2070-\u218f\u2c00-\u2fef\u3001-\ud7ff\uf900-\ufdcf\ufdf0-\ufffd\U00010000-\U000effff"
)
_NAME_CHARS = _NAME_START_CHARS + "\\-.0-9\u00b7\u0300-\u036f\u203f\u2040"
_ID_REFERENCE_URI = re.compile(f"#[{_NAME_START_CHARS}][{_NAME_CHARS}]*\\Z")

# xmlsec reads these attributes in any namespace, and libxml2 registers xml:id as an ID ahead of python3-saml's
# ID attributes, so either lets xmlsec resolve a different value or element than lxml and python3-saml check.
_NAMESPACE_BLIND_ATTRIBUTES = frozenset({"Algorithm", "ID", "Id", "Type", "URI"})
_XML_ID = "{http://www.w3.org/XML/1998/namespace}id"

# Real IdP responses are a few KB to a few hundred KB; this bounds the parse before any tenant lookup.
MAX_SAML_RESPONSE_LENGTH = 1_000_000

# xmlsec checks the DigestMethod against the same allowlist as the transforms.
_ENABLED_XMLSEC_REFERENCE_TRANSFORMS = (
    xmlsec.constants.TransformEnveloped,
    xmlsec.constants.TransformExclC14N,
    xmlsec.constants.TransformExclC14NWithComments,
    xmlsec.constants.TransformInclC14N,
    xmlsec.constants.TransformInclC14NWithComments,
    xmlsec.constants.TransformSha1,
    xmlsec.constants.TransformSha256,
    xmlsec.constants.TransformSha384,
    xmlsec.constants.TransformSha512,
)


def screen_saml_response(saml_response_b64: str) -> str | None:
    """Uses python3-saml's own decoder and parser so both see the same document."""
    if len(saml_response_b64) > MAX_SAML_RESPONSE_LENGTH:
        return "response too large"
    try:
        document = OneLogin_Saml2_XML.to_etree(OneLogin_Saml2_Utils.b64decode(saml_response_b64))
    except Exception:
        return "unparseable response"
    for node in document.iter():
        if isinstance(node.tag, str):
            rejection = _screen_element(node)
            if rejection:
                return rejection
    return None


def _screen_element(node: etree._Element) -> str | None:
    tag = node.tag
    if any(_is_ambiguous_attribute(key) for key in node.attrib):
        return "ambiguous attribute"
    if tag.startswith(_XSLT_NAMESPACE):
        return "XSLT element"
    if tag == f"{_DS}Transform" and node.get("Algorithm") not in ALLOWED_REFERENCE_TRANSFORMS:
        return "disallowed transform"
    if tag == f"{_DS}SignedInfo" and len(node.findall(f"{_DS}Reference")) != 1:
        return "reference count"
    if tag == f"{_DS}Reference" and not _is_id_reference(node.get("URI")):
        return "reference URI"
    if tag == f"{_DS}RetrievalMethod":
        return "RetrievalMethod"
    return None


def _is_id_reference(uri: str | None) -> bool:
    return uri == "" or (uri is not None and _ID_REFERENCE_URI.match(uri) is not None)


def _is_ambiguous_attribute(key: str) -> bool:
    return key == _XML_ID or (key.startswith("{") and key.rpartition("}")[2] in _NAMESPACE_BLIND_ATTRIBUTES)


class _RestrictedSignatureContext(xmlsec.SignatureContext):
    def __init__(self, *args: object, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)
        for transform in _ENABLED_XMLSEC_REFERENCE_TRANSFORMS:
            self.enable_reference_transform(transform)
        self.enabled_reference_uris = (
            xmlsec.constants.TransformUriTypeSameDocument | xmlsec.constants.TransformUriTypeEmpty
        )


def install_signature_context_allowlist() -> None:
    # python3-saml resolves xmlsec.SignatureContext at call time and never restricts transforms itself.
    if not issubclass(xmlsec.SignatureContext, _RestrictedSignatureContext):
        setattr(xmlsec, "SignatureContext", _RestrictedSignatureContext)  # noqa: B010
