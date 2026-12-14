"""Single CPU inference in a child process. The parent enforces the deadline."""
import json
import sys

from agent_service.contracts import ServiceError


def main():
    import torch
    torch.set_num_threads(2)
    audio, model, route = sys.argv[1:]
    text = sys.stdin.buffer.read(40001).decode('utf-8')
    try:
        if route == 'mixed':
            from .alignment_sensevoice import align
            result = align(audio, text, model)
        elif route == 'mandarin':
            from .alignment_wenet import MandarinAligner
            result = MandarinAligner(model).align(audio, text)
        else:
            raise ValueError('Unknown alignment route')
        print(json.dumps(dict(beats=result['beats'], alignment=result['alignment']), allow_nan=False))
    except ServiceError as error:
        print(json.dumps(dict(error=error.code)))


if __name__ == '__main__':
    main()
