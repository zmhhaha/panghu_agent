"""Validate declarative layer programs from technical planning before dispatch."""
from math import isfinite
from .contracts import ServiceError
import re


def validate(program):
    def need(ok):
        if not ok:
            raise ServiceError('technical_layer_program_invalid',422)
    need(type(program) is list and 1 <= len(program) <= 12)
    for actor in program:
        need(type(actor) is dict and set(actor)=={'shape','color','keys','role'})
        need(actor['shape'] in ('box','sphere','triangle','cube','ball','ring') and
             actor['role'] in ('background','character','effect','title','prop'))
        need(type(actor['color']) is str and re.fullmatch('#[0-9a-fA-F]{6}',actor['color']))
        need(type(actor['keys']) is list and 1 <= len(actor['keys']) <= 24)
        prev=-1
        for key in actor['keys']:
            need(type(key) is list and len(key)==6 and all(type(n) in (float,int)
                and abs(n)<=4096 and isfinite(n) for n in key))
            t,x,y,size,angle,alpha=key
            need(prev<t<=1 and t>=0 and 0<=x<=1 and 0<=y<=1 and 0<size<=1 and 0<=alpha<=1)
            prev=t
    return program


def split(program):
    groups={}
    for actor in validate(program):
        shape=actor['shape']
        engine='three' if shape in ('cube','ball') else 'svg' if shape in ('ring','triangle') else 'canvas'
        groups.setdefault((actor['role'],engine),[]).append(actor)
    return [(role,engine,items) for (role,engine),items in groups.items()]
