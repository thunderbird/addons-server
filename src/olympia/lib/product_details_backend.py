import json

from product_details.storage import PDFileStorage


class NoCachePDFileStorage(PDFileStorage):
    """Keep each requested product-details file parsed in the worker."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._json_data = {}

    def data(self, name):
        data = self._json_data.get(name)
        if data is not None:
            return data

        content = self.content(name)
        if not content:
            return None
        try:
            data = json.loads(content)
        except ValueError:
            return None

        self._json_data[name] = data
        return data
