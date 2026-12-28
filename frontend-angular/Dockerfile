# Multi-stage build for the V6 Angular Dashboard served by Nginx on Cloud Run.
# Keep frontend/ (React) intact for independent rollback without reverting backend services.

FROM node:22-alpine AS build
WORKDIR /app
COPY package.json package-lock.json* ./
RUN npm ci --no-audit --no-fund
COPY . .
RUN npm run build

FROM nginx:1.27-alpine AS runtime
COPY --from=build /app/dist/job-posting-tracker/browser /usr/share/nginx/html
COPY nginx/jobalerts-angular.conf /etc/nginx/conf.d/default.conf
EXPOSE 8080
CMD ["nginx", "-g", "daemon off;"]
