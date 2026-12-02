"""URL Preview Service: fetches a web page and returns its title, description and favicon.

A separate FastAPI application with its own settings, Dockerfile and container.
It never imports the shortener's code (`app`) and owns no database.
"""
