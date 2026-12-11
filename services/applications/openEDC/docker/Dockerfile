FROM docker.io/httpd:2.4.56

LABEL IMAGE="openedc"
LABEL VERSION="0.1.0"
LABEL BUILD_IGNORE="False"

WORKDIR /kaapana/app

ADD https://github.com/imi-muenster/OpenEDC.git#ca70577daa7b7bc34d3d586e564c7222636bddd7 /usr/local/apache2/htdocs/openedc

