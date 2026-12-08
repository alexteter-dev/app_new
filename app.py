from server.app import app
from server.config import SERVER_HOST, SERVER_PORT


if __name__ == '__main__':
    app.run(host=SERVER_HOST, port=SERVER_PORT, threaded=True)
