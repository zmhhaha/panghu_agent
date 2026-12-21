"""Pure identity matching shared by the API and isolated render executors."""

LABEL = 'video-workbench.panghuer.top/'
ANNOTATION = LABEL + 'binding'


def _subset(expected, actual):
    if isinstance(expected, dict):
        return isinstance(actual, dict) and all(k in actual and _subset(v, actual[k]) for k, v in expected.items())
    if isinstance(expected, list):
        return isinstance(actual, list) and len(expected) == len(actual) and all(_subset(a, b) for a, b in zip(expected, actual))
    return expected == actual
