# The assignment-3 ingest server, built and run locally so the concierge's tools call the real
# endpoints - including the leaderboard endpoint added for assignment 4 - rather than a stub.
FROM maven:3.9-eclipse-temurin-11 AS build
WORKDIR /src
COPY pom.xml .
COPY server-v3/pom.xml server-v3/
COPY consumer-v3/pom.xml consumer-v3/
COPY client/pom.xml client/
COPY server-v3/src server-v3/src
RUN mvn -q -pl server-v3 -am package -DskipTests

FROM tomcat:9-jre11
RUN rm -rf /usr/local/tomcat/webapps/*
COPY --from=build /src/server-v3/target/skitrak.war /usr/local/tomcat/webapps/skitrak.war
EXPOSE 8080
