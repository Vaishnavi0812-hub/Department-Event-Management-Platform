// CI/CD for the Department Event Management Platform.
//   GitHub (poll) -> test (pytest + Postgres) -> build image -> push to Docker Hub -> deploy to minikube
//
// Jenkins credentials this pipeline expects (Manage Jenkins -> Credentials):
//   dockerhub-creds      Username with password: Docker Hub username + an access token
//   kubeconfig-minikube  Secret file: kubeconfig made by scripts/jenkins-kubeconfig.ps1
pipeline {
    agent any

    options {
        timestamps()
        disableConcurrentBuilds()
        buildDiscarder(logRotator(numToKeepStr: '15'))
        timeout(time: 45, unit: 'MINUTES')
    }

    // Jenkins on localhost can't receive GitHub webhooks, so it checks GitHub for new commits every ~2 minutes.
    triggers {
        pollSCM('H/2 * * * *')
    }

    environment {
        APP_NAME  = 'event-app'
        NAMESPACE = 'events'
        CI_NET    = "evci-${env.BUILD_NUMBER}"
        CI_DB     = "evci-db-${env.BUILD_NUMBER}"
    }

    stages {
        stage('Checkout') {
            steps {
                checkout scm
                script {
                    env.TAG = "${env.BUILD_NUMBER}-${sh(returnStdout: true, script: 'git rev-parse --short HEAD').trim()}"
                }
                echo "Building ${env.APP_NAME}:${env.TAG}"
            }
        }

        stage('Test') {
            steps {
                sh '''
                    set -eu
                    docker network create "$CI_NET"
                    docker run -d --name "$CI_DB" --network "$CI_NET" \
                        -e POSTGRES_DB=eventsdb -e POSTGRES_USER=eventuser -e POSTGRES_PASSWORD=eventpass \
                        postgres:16-alpine
                    docker build --target test -t "$APP_NAME-test:$TAG" app
                    docker run --rm --network "$CI_NET" -e DB_HOST="$CI_DB" "$APP_NAME-test:$TAG"
                '''
            }
            post {
                always {
                    sh '''
                        docker rm -f "$CI_DB" >/dev/null 2>&1 || true
                        docker network rm "$CI_NET" >/dev/null 2>&1 || true
                        docker rmi "$APP_NAME-test:$TAG" >/dev/null 2>&1 || true
                    '''
                }
            }
        }

        stage('Build & push to Docker Hub') {
            steps {
                withCredentials([usernamePassword(credentialsId: 'dockerhub-creds',
                                                  usernameVariable: 'DH_USER', passwordVariable: 'DH_TOKEN')]) {
                    sh '''
                        set -eu
                        IMAGE="$DH_USER/$APP_NAME"
                        docker build -t "$IMAGE:$TAG" -t "$IMAGE:latest" app
                        echo "$DH_TOKEN" | docker login -u "$DH_USER" --password-stdin
                        docker push "$IMAGE:$TAG"
                        docker push "$IMAGE:latest"
                        docker logout
                        echo "$IMAGE:$TAG" > .deploy-image
                    '''
                }
            }
        }

        stage('Deploy to minikube') {
            steps {
                withCredentials([file(credentialsId: 'kubeconfig-minikube', variable: 'KUBECONFIG')]) {
                    sh '''
                        set -eu
                        IMAGE="$(cat .deploy-image)"
                        kubectl cluster-info >/dev/null || {
                            echo "Can't reach minikube. Is it running, and was Jenkins started after it (see README)?"; exit 1; }

                        kubectl apply -f k8s/00-namespace.yaml

                        # app-secrets is never stored in git. Create it on the first deploy (or when it is from
                        # the older version without an admin signup code). The code itself is not printed here.
                        if [ -z "$(kubectl -n "$NAMESPACE" get secret app-secrets -o jsonpath='{.data.ADMIN_SIGNUP_CODE}' 2>/dev/null)" ]; then
                            kubectl -n "$NAMESPACE" delete secret app-secrets --ignore-not-found
                            kubectl -n "$NAMESPACE" create secret generic app-secrets \
                                --from-literal=ADMIN_SIGNUP_CODE="$(head -c 64 /dev/urandom | tr -dc 'A-Za-z0-9' | head -c 16)" \
                                --from-literal=FLASK_SECRET_KEY="$(head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \\n')"
                            echo "Created app-secrets. Read the admin signup code with:"
                            echo "  kubectl -n $NAMESPACE get secret app-secrets -o jsonpath='{.data.ADMIN_SIGNUP_CODE}' | base64 -d"
                        fi

                        kubectl apply -f k8s/01-configmap.yaml -f k8s/02-secret.yaml -f k8s/03-postgres.yaml
                        # The manifest uses the locally built image (for the Ansible path); here we deploy the
                        # image just pushed to Docker Hub, so minikube pulls it.
                        sed -e "s#image: event-app:1.0#image: $IMAGE#" \
                            -e "s#imagePullPolicy: Never#imagePullPolicy: IfNotPresent#" \
                            k8s/04-app.yaml | kubectl apply -f -

                        kubectl -n "$NAMESPACE" rollout status deployment/postgres --timeout=180s
                        kubectl -n "$NAMESPACE" rollout status deployment/event-app --timeout=600s
                        kubectl -n "$NAMESPACE" get pods -o wide
                    '''
                }
            }
        }
    }

    post {
        success {
            echo "Deployed ${env.APP_NAME}:${env.TAG}. Open it with: minikube service event-app -n events --url"
        }
        always {
            sh 'rm -f .deploy-image'
        }
    }
}
