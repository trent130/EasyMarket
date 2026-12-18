




def _parse_pagination(request, default_page_size=20):
    """Parse page/page_size query params, clamping them to safe values.

    Returns (page, page_size), or None when either value is not an integer.
    """
    try:
        page = int(request.GET.get('page', 1))
        page_size = int(request.GET.get('page_size', default_page_size))
    except (TypeError, ValueError):
        return None
    return max(page, 1), max(page_size, 1)
