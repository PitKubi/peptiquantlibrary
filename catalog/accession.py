def canonical_accession(accession):
    """UniProt accession without isoform suffix, upper case: the form the
    reference proteomes and the pathway memberships are keyed by."""
    return (accession or '').strip().upper().split('-')[0]
